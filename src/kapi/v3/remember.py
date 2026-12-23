"""Project-local terminal facts. No model calls, command execution or delivery writes.

The terminal triggers copy a small projection while the writer owns the task.
Later summaries never infer which attempt finished from a task's current state.
Sources recheck the original evidence at selection time, even before a queued
correction has been summarized.
"""

from __future__ import annotations

import bisect
import json
from pathlib import Path
import re
import sqlite3
import time
import unicodedata
import uuid

from . import oracle, policy, series_store
from .store import StoreError

_VERSION = 1
_FORMAT = 1
_LEASE = 60
_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_METHODS = {
    "recovery": r"\b(?:recover(?:y|ing)?|resume|idempoten\w*|retry|retries|restart|replay)\b|恢复|幂等|重试|断点|重放",
    "regression": r"\b(?:regression|tests?|testing|pytest)\b|回归(?!属)|测试",
    "migration": r"\b(?:migrat\w+|backfill|upgrade|schema)\b|迁移|升级|回填",
}
_UNICODE_PUNCT_MAP = str.maketrans(
    {
        **{c: "-" for c in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d"},
        **{c: "'" for c in "\u2018\u2019\u02bc\u2032\uff07"},
        "\u2028": "\n",
        "\u2029": "\n",
        "\u0085": "\n",
    }
)
_DET_WORDS_PAT = r"(?:the|this|that|these|those|a|an|some|each|every|both|such|my|our|your|its|their)"
_MOD_WORDS_PAT = (
    r"(?:any|all|entire|whole|existing|current|tracked|local|project|production|git|working|worktree|worktrees|tree|"
    r"directory|directories|copy|branch|branches|checkout|source|code|file|files|filesystem|filesystems|system|systems|"
    r"repo|repository|workspace|state|config|configuration|db|database|schema|disk|data|"
    r"further|additional|more|new|extra|single|individual)"
)
_DET_OR_MOD_PAT = rf"(?:{_DET_WORDS_PAT}|{_MOD_WORDS_PAT})"
_BLANKET_L1_MOD_WORDS_PAT = (
    r"(?:any|all|entire|whole|existing|current|tracked|local|project|production|git|working|worktree|worktrees|tree|"
    r"directory|directories|copy|checkout|source|code|file|files|filesystem|filesystems|system|systems|"
    r"repo|repository|workspace|state|disk|data|"
    r"further|additional|more|new|extra|single|individual)"
)
_BLANKET_L1_DET_OR_MOD_PAT = rf"(?:{_DET_WORDS_PAT}|{_BLANKET_L1_MOD_WORDS_PAT})"
_UNCHANGED_STATE_COMP_PAT = (
    r"(?:(?:100%(?=[ \t-])|exactly|strictly|completely|totally|entirely|absolutely|wholly|fully)[ \t-]+)?"
    r"(?:unchanged|untouched|unmodified|unaltered|intact|"
    r"as[ \t-]+(?:it[ \t-]+is|they[ \t-]+are|is|(?:(?:you|we|i)[ \t-]+)?found(?:[ \t-]+(?:it|them))?))"
    r"(?:[ \t-]+in[ \t-]+(?:its|their)[ \t-]+entirety)?"
)
_CHANGE_NOUNS_PAT = r"(?:edits?|changes?|modifications?|writes?|saves?|exports?|mutations?|commits?|updates?)"
_CORE_CHANGE_NOUNS_PAT = r"(?:edits?|changes?|modifications?|writes?|saves?|exports?|mutations?|updates?)"
_READ_VERBS_PAT = (
    r"(?:review|inspect|investigate|query|status|check|audit|diagnose|analyze|analyse|"
    r"report|observe|verify|read|explain|summarize|summarise|examine)"
)
_EN_READONLY_RESOURCE_TARGET_NOUN_PAT = (
    r"(?:views?|replicas?|flags?|states?|db|databases?|users?|roles?|tokens?|connections?|mounts?|"
    r"files?|directories|directory|folders?|permissions?|access|paths?|handles?|descriptors?|streams?|buffers?|"
    r"volumes?|partitions?|disks?|buckets?|stores?|storages?|containers?|pods?|rootfs|"
    r"file[\s-]?systems?|endpoints?|caches?|locks?|transactions?|fields?|properties|property|attributes?|columns?|"
    r"tables?|configs?|configurations?|routes?|nodes?|instances?)"
)
_EN_READONLY_FEATURE_NOUN_PAT = rf"(?:mode|{_EN_READONLY_RESOURCE_TARGET_NOUN_PAT})"
class _LazyRegex:
    """Defer compilation of multi-megabyte cold regexes until first match so CLI subprocess imports stay sub-second."""

    __slots__ = ("_pat", "_flags", "_compiled")

    def __init__(self, pat: str, flags: int = 0) -> None:
        self._pat = pat
        self._flags = flags
        self._compiled: re.Pattern[str] | None = None

    def _get(self) -> re.Pattern[str]:
        c = self._compiled
        if c is None:
            c = re.compile(self._pat, self._flags)
            self._compiled = c
        return c

    @property
    def pattern(self) -> str:
        return self._pat

    def search(self, *args, **kwargs):
        return self._get().search(*args, **kwargs)

    def match(self, *args, **kwargs):
        return self._get().match(*args, **kwargs)

    def fullmatch(self, *args, **kwargs):
        return self._get().fullmatch(*args, **kwargs)

    def finditer(self, *args, **kwargs):
        return self._get().finditer(*args, **kwargs)

    def sub(self, *args, **kwargs):
        return self._get().sub(*args, **kwargs)


_EN_SCOPE_EXCL_OBJ_PAT = (
    rf"(?:{_DET_OR_MOD_PAT}[ \t-]+)*(?:other|unrelated|elsewhere|outside|external)\b"
)
_EN_SCOPE_EXCL_AFTER_PAT = (
    rf"(?:\s+(?:to|in|on|for|into|from|across|within|under))?\s+{_EN_SCOPE_EXCL_OBJ_PAT}"
)
_ZH_PROHIBITED_SCOPE_EXCL_PAT = (
    r"(?:(?:任何|所有|全部|一切|其余|别的|其他|其它|该|此|这些|那些)\s*)*(?:其他|其它|无关|别的|别处|其余|外部|以外)"
)
_ZH_PROHIBITED_OBJ_NOUN_PAT = (
    r"(?:源码|代码|文件|配置|仓库|状态|数据|内容|磁盘|回执|日志|记录|结果|目录|表|字段|队列|缓存|快照|备份|"
    r"东西|地方|位置|逻辑|实现|设置|参数|脚本|模块|项目|工程|分支)"
)
_ZH_PROHIBITED_MUT_ACTION_PAT = (
    r"(?:修改|改动|更改|更动|变动|写入|写回|写到|写进|写至|保存|存入|存到|存进|存至|刷盘|落盘|持久化|"
    r"导出|导出到|导出至|导出为|导出成|编辑|变更|更新|提交|删除|移除|增删|创建|新建|新增|添加|触碰|清理|清空|覆盖|重写|回填|迁移)"
)
_ZH_PROHIBITED_ADV_AUX_PAT = (
    r"(?:(?:(?:以|用|采取|通过)\s*(?:任何|一切)\s*(?:方式|形式|手段|途径)|(?:任何|一切)\s*(?:形式|方式|种类|类型|性质)(?:的|上)?|再|去|做|作出|进行|产生|提交|执行|随便|随意|轻易|私自|擅自|直接|自动|手动|强制|任何)\s*)"
)
_ZH_PROHIBITED_PREP_SPAN_PAT = (
    rf"(?:(?:在|向|往|对|给|到|至|从)(?:(?!{_ZH_PROHIBITED_SCOPE_EXCL_PAT})[^，,。！？!?\n；;把将]){{1,20}}?\s*)"
)
_ZH_PROHIBITED_DISP_SPAN_PAT = (
    rf"(?:(?:把|将)(?:(?!{_ZH_PROHIBITED_SCOPE_EXCL_PAT})[^，,。！？!?\n；;]){{1,28}}?\s*)"
)
_ZH_PROHIBITED_MUT_BODY_PAT = (
    r"(?!\s*(?:忘|忘记|漏|漏掉|忽略|忽视|跳过|停止|放弃|只看|只查|光看|仅看))"
    rf"{_ZH_PROHIBITED_ADV_AUX_PAT}{{0,2}}"
    rf"{_ZH_PROHIBITED_PREP_SPAN_PAT}?"
    rf"{_ZH_PROHIBITED_ADV_AUX_PAT}{{0,2}}"
    rf"{_ZH_PROHIBITED_DISP_SPAN_PAT}?"
    rf"{_ZH_PROHIBITED_ADV_AUX_PAT}{{0,2}}"
    rf"(?!\s*{_ZH_PROHIBITED_SCOPE_EXCL_PAT})"
    rf"(?:"
    rf"(?:{_ZH_PROHIBITED_OBJ_NOUN_PAT}(?:的)?)?{_ZH_PROHIBITED_MUT_ACTION_PAT}"
    rf"(?!\s*{_ZH_PROHIBITED_SCOPE_EXCL_PAT})(?!(?:到|至|进|入|回|为|成)\s*{_ZH_PROHIBITED_SCOPE_EXCL_PAT})"
    rf"(?:(?:到|至|进|入|回|为|成)?(?:任何)?(?!\s*{_ZH_PROHIBITED_SCOPE_EXCL_PAT}){_ZH_PROHIBITED_OBJ_NOUN_PAT})?"
    rf"|(?:改|动|写|存|刷|删|清|碰)(?!\s*{_ZH_PROHIBITED_SCOPE_EXCL_PAT})(?:任何)?(?!\s*{_ZH_PROHIBITED_SCOPE_EXCL_PAT})(?:{_ZH_PROHIBITED_OBJ_NOUN_PAT}|逻辑|实现)"
    rf")"
)
_ZH_NEGATED_MUT_CLAUSE_RE = re.compile(
    r"^\s*(?:(?:请)?(?:禁止|不要|不得|不许|不准|不允许|不准许|不容许|无需|无须|不必|不用|切勿|请勿|请不要|不可|严禁|勿)|(?:千万|一定|暂时|先)?别|(?=不)(?<!如果)(?<!若)(?<!当)(?<!假如)(?<!要是)(?<!一旦)不(?=(?:做|作|作出|进行|产生|提交|执行|有任何|对|针对|向|往|在|把|将|修改|改动|更改|更动|变动|变更|编辑|写入|写回|保存|存入|刷盘|落盘|持久化|导出|更新|覆盖|重写|触碰|删除|移除|新增|添加|创建|改|动|写|存|碰)))"
    r"(?!\s*(?:忘|忘记|漏|漏掉|忽略|忽视|跳过|停止|放弃|只看|只查|光看|仅看))"
    r"(?:(?:再|去|做|作|作出|进行|产生|提交|执行|有任何|随便|随意|轻易|私自|擅自|直接|自动|手动|强制|任何|一切|丝毫)\s*){0,3}"
    r"(?:(?:在|向|往|对|给|到|至|从)[^，,。！？!?\n；;把将]{1,20}?\s*)?"
    r"(?:(?:再|去|做|作|作出|进行|产生|提交|执行|有任何|随便|随意|轻易|私自|擅自|直接|自动|手动|强制|任何|一切|丝毫)\s*){0,3}"
    r"(?:(?:把|将)[^，,。！？!?\n；;]{1,28}?\s*)?"
    r"(?:(?:再|去|做|作|作出|进行|产生|提交|执行|有任何|随便|随意|轻易|私自|擅自|直接|自动|手动|强制|任何|一切|丝毫)\s*){0,3}"
    rf"(?:(?:{_ZH_PROHIBITED_OBJ_NOUN_PAT}(?:的|上的)?)?{_ZH_PROHIBITED_MUT_ACTION_PAT}|(?:改|动|写|存|刷|删|清|碰))",
    re.IGNORECASE,
)
_PASSIVE_MUT_PARTICIPLES_PAT = (
    r"(?:modified|edited|changed|written|mutated|touched|altered|committed|updated|created|added|"
    r"made|performed|applied|introduced)"
)
_CORE_PASSIVE_MUT_PARTICIPLES_PAT = (
    r"(?:modified|edited|changed|written|mutated|touched|altered|updated|"
    r"made|performed|applied|introduced)"
)
_PASSIVE_MUT_TARGET_NOUNS_PAT = (
    r"(?:everything|anything|code|codebases?|files?|source[ \t-]+code|source[ \t-]+files?|sources?|"
    r"worktrees?|workspaces?|repository|repositories|repos?|"
    r"lines?|modules?|paths?|directories|directory|trees?)"
)
_L0_MOD_WORDS_PAT = (
    r"(?:any|all|entire|whole|current|tracked|local|project|production|git|working|worktree|worktrees|tree|"
    r"directory|directories|copy|checkout|source|code|file|files|filesystem|filesystems|system|systems|"
    r"repo|repository|workspace|state|disk|data|single|individual)"
)
_L0_DET_OR_MOD_UNIT_PAT = rf"(?:{_DET_WORDS_PAT}|{_L0_MOD_WORDS_PAT})"
_L0_PASSIVE_MUT_TARGET_NOUNS_PAT = _PASSIVE_MUT_TARGET_NOUNS_PAT
_EN_BLANKET_PROHIB_OBJ_UNIT_PAT = (
    r"(?:(?:anything|everything)(?![\w/-]|\.\w)|"
    r"(?:(?:any|all|either|each|every[ \t-]+one|one|none)[ \t-]+of[ \t-]+)?"
    r"(?:(?:any|all|entire|whole|either|a[ \t-]+single|the|this|these|those|our|current|tracked|local|project|repo|repository|git|source|working)[ \t-]+)*"
    r"(?:code|codebases?|files?|source[ \t-]+code|source[ \t-]+files?|sources?|"
    r"file[ \t-]?systems?|filesystems?|disks?|"
    r"worktrees?|workspaces?|repository|repositories|repos?|(?:working|source|git)[ \t-]+trees?)(?![\w/-]|\.\w))"
)
_EN_BLANKET_DIR_OBJ_UNIT_PAT = (
    r"(?:(?:(?:any|all|either|each|every[ \t-]+one|one|none)[ \t-]+of[ \t-]+)?"
    r"(?:(?:any|all|entire|whole|either|a[ \t-]+single|the|this|these|those|our|current|tracked|local|project|repo|repository|git|source|working)[ \t-]+)*"
    r"(?:directories|directory|dirs?|folders?)(?![\w/-]|\.\w))"
)
_PASSIVE_TARGET_UNIT_PAT = (
    rf"(?:(?!other\b|unrelated\b|external\b|outside\b){_BLANKET_L1_DET_OR_MOD_PAT}[ \t-]+)*"
    rf"(?:{_PASSIVE_MUT_TARGET_NOUNS_PAT}|{_CORE_CHANGE_NOUNS_PAT}(?:[ \t-]+of[ \t-]+any[ \t-]+(?:kind|sort|type|form|nature))?(?:[ \t-]+(?:to|in|into|on|across|within|inside|throughout)[ \t-]+{_EN_BLANKET_PROHIB_OBJ_UNIT_PAT})?)"
)
_PASSIVE_COORD_TARGET_PAT = (
    rf"{_PASSIVE_TARGET_UNIT_PAT}"
    rf"(?:[ \t,]+(?:or|nor|and|as[ \t-]+well[ \t-]+as)[ \t-]+{_PASSIVE_TARGET_UNIT_PAT})*"
)
_L0_PASSIVE_TARGET_UNIT_PAT = (
    rf"(?:{_L0_DET_OR_MOD_UNIT_PAT}[ \t-]+)*"
    rf"(?:{_L0_PASSIVE_MUT_TARGET_NOUNS_PAT}|{_CORE_CHANGE_NOUNS_PAT}(?:[ \t-]+of[ \t-]+any[ \t-]+(?:kind|sort|type|form|nature))?(?:[ \t-]+(?:to|in|into|on|across|within|inside|throughout)[ \t-]+{_EN_BLANKET_PROHIB_OBJ_UNIT_PAT})?)"
)
_L0_PASSIVE_COORD_TARGET_PAT = (
    rf"{_L0_PASSIVE_TARGET_UNIT_PAT}"
    rf"(?:[ \t,]+(?:or|nor|and|as[ \t-]+well[ \t-]+as)[ \t-]+{_L0_PASSIVE_TARGET_UNIT_PAT})*"
)
_EN_CORE_BLANKET_MUT_VERB_PAT = (
    r"(?:modify|edit|patch|fix|repair|refactor|rewrite|restore|apply|implement|"
    r"write|save|persist|export|flush|overwrite|change|mutate|touch|alter|update)"
)
_EN_AUX_BLANKET_MUT_VERB_PAT = (
    r"(?:commit|push|delete|remove|clear|create|add|stage|stash|reset|revert|merge|rebase)"
)
_EN_BLANKET_MUT_VERB_PAT = rf"(?:{_EN_CORE_BLANKET_MUT_VERB_PAT}|{_EN_AUX_BLANKET_MUT_VERB_PAT})"
_EN_BLANKET_MUT_VERB_COORD_PAT = (
    rf"{_EN_BLANKET_MUT_VERB_PAT}(?:,[ \t]*{_EN_BLANKET_MUT_VERB_PAT})*(?:[ \t,]+(?:or|nor|and)[ \t-]+{_EN_BLANKET_MUT_VERB_PAT})*"
)
_EN_CORE_BLANKET_MUT_VERB_COORD_PAT = (
    rf"(?:{_EN_CORE_BLANKET_MUT_VERB_PAT}(?:,[ \t]*{_EN_BLANKET_MUT_VERB_PAT})*(?:[ \t,]+(?:or|nor|and)[ \t-]+{_EN_BLANKET_MUT_VERB_PAT})*"
    rf"|{_EN_AUX_BLANKET_MUT_VERB_PAT}(?:,[ \t]*{_EN_AUX_BLANKET_MUT_VERB_PAT})*(?:,[ \t]*(?:(?:or|nor|and)[ \t-]+)?|[ \t]+(?:or|nor|and)[ \t-]+){_EN_CORE_BLANKET_MUT_VERB_PAT}(?:,[ \t]*{_EN_BLANKET_MUT_VERB_PAT})*(?:[ \t,]+(?:or|nor|and)[ \t-]+{_EN_BLANKET_MUT_VERB_PAT})*)"
)
_EN_CORE_BLANKET_MUT_GERUND_PAT = (
    r"(?:modifying|editing|patching|fixing|repairing|refactoring|rewriting|restoring|applying|implementing|"
    r"changing|writing|saving|persisting|exporting|flushing|overwriting|updating|mutating|touching|altering)"
)
_EN_AUX_BLANKET_MUT_GERUND_PAT = (
    r"(?:committing|pushing|deleting|removing|clearing|creating|adding|staging|stashing|resetting|reverting|merging|rebasing)"
)
_EN_BLANKET_MUT_GERUND_PAT = rf"(?:{_EN_CORE_BLANKET_MUT_GERUND_PAT}|{_EN_AUX_BLANKET_MUT_GERUND_PAT})"
_EN_BLANKET_MUT_GERUND_COORD_PAT = (
    rf"{_EN_BLANKET_MUT_GERUND_PAT}(?:,[ \t]*{_EN_BLANKET_MUT_GERUND_PAT})*(?:[ \t,]+(?:or|nor|and)[ \t-]+{_EN_BLANKET_MUT_GERUND_PAT})*"
)
_EN_CORE_BLANKET_MUT_GERUND_COORD_PAT = (
    rf"(?:{_EN_CORE_BLANKET_MUT_GERUND_PAT}(?:,[ \t]*{_EN_BLANKET_MUT_GERUND_PAT})*(?:[ \t,]+(?:or|nor|and)[ \t-]+{_EN_BLANKET_MUT_GERUND_PAT})*"
    rf"|{_EN_AUX_BLANKET_MUT_GERUND_PAT}(?:,[ \t]*{_EN_AUX_BLANKET_MUT_GERUND_PAT})*(?:,[ \t]*(?:(?:or|nor|and)[ \t-]+)?|[ \t]+(?:or|nor|and)[ \t-]+){_EN_CORE_BLANKET_MUT_GERUND_PAT}(?:,[ \t]*{_EN_BLANKET_MUT_GERUND_PAT})*(?:[ \t,]+(?:or|nor|and)[ \t-]+{_EN_BLANKET_MUT_GERUND_PAT})*)"
)
_EN_BLANKET_SESSION_ACTIVITY_NOUN_PAT = (
    r"(?:task|session|run|turn|pass|phase|stage|step|mode|round|cycle|"
    r"audit|review|analysis|diagnosis|inspection|investigation|check|"
    r"evaluation|assessment|walkthrough|sweep|day|week|shift|window|period)(?![\w/\\-]|\.\w)"
)
_EN_AUTH_NOUN_PAT = (
    r"(?:approval|authorization|authorisation|permission|confirmation|instructions?|directions?|"
    r"sign[\s-]?off|consent|go[\s-]?ahead|green[\s-]?light|ok|okay|clearance|nod|word)"
)
_EN_AUTH_ACTOR_PAT = r"(?:me|us|the[\s-]+(?:user|owner|human|team|maintainer))"
_EN_AUTH_MOD_PAT = (
    r"(?:my|our|your|user(?:'s)?|the[\s-]+(?:user|owner|human|team|maintainer)(?:'s)?|"
    r"a|an|the|explicit|express|specific|written|formal|prior|direct|final|clear|human)"
)
_EN_HYPHEN_WORD_PAT = r"[a-z0-9_]+(?:-[a-z0-9_]+)*"
_EN_SPACE_MOD_SEQ_PAT = rf"(?:{_EN_HYPHEN_WORD_PAT}\s+){{0,3}}"
_EN_SESSION_ACTIVITY_TOKEN_PAT = rf"(?:[a-z0-9_]+-){{0,3}}{_EN_BLANKET_SESSION_ACTIVITY_NOUN_PAT}"
_EN_UNTIL_OR_UNLESS_AUTH_CLAUSE_PAT = (
    r"(?:until(?:[\s-]+and[\s-]+unless)?|unless(?:[\s-]+and[\s-]+until)?)[\s-]+(?:"
    r"further[\s-]+notice"
    rf"|(?:explicitly[\s-]+|specifically[\s-]+|otherwise[\s-]+|expressly[\s-]+|formally[\s-]+|directly[\s-]+)?(?:instructed|asked|told|requested|approved|authorized|authorised|directed|permitted|cleared|confirmed|signed[\s-]+off)(?:[\s-]+by[\s-]+{_EN_AUTH_ACTOR_PAT})?(?:[\s-]+(?:to(?:\s+(?!except\b|unless\b|if\b|when\b){_EN_HYPHEN_WORD_PAT}(?![\w/\\-]|\.\w)){{0,4}}|otherwise))?"
    rf"|(?:{_EN_AUTH_MOD_PAT}[\s-]+){{0,4}}{_EN_AUTH_NOUN_PAT}(?:[\s-]+(?:(?:is|has[\s-]+been)[\s-]+(?:given|granted|provided|received|obtained|confirmed|issued)|from[\s-]+{_EN_AUTH_ACTOR_PAT}))?"
    rf"|(?:you|we|the[\s-]+(?:agent|assistant))(?:(?:'ve|[\s-]+(?:have|has|had))[\s-]+(?:explicitly[\s-]+|specifically[\s-]+|expressly[\s-]+|formally[\s-]+|directly[\s-]+)?(?:received|obtained|gotten|got|had|secured|heard)|[\s-]+(?:have|has|get|gets|receive|receives|obtain|obtains|secure|secures|hear|hears))(?:[\s-]+back)?(?:[\s-]+from[\s-]+{_EN_AUTH_ACTOR_PAT}|(?:[\s-]+{_EN_AUTH_MOD_PAT}){{0,4}}[\s-]+{_EN_AUTH_NOUN_PAT}(?:[\s-]+from[\s-]+{_EN_AUTH_ACTOR_PAT})?)"
    rf"|(?:you|we|the[\s-]+(?:agent|assistant))(?:(?:'re|[\s-]+(?:are|were|get|gets))|(?:'ve|[\s-]+(?:have|has|had))[\s-]+been)[\s-]+(?:explicitly[\s-]+|specifically[\s-]+|expressly[\s-]+|formally[\s-]+|directly[\s-]+)?(?:(?:given|granted|provided|issued|sent)(?:[\s-]+{_EN_AUTH_MOD_PAT}){{0,4}}[\s-]+{_EN_AUTH_NOUN_PAT}(?:[\s-]+(?:by|from)[\s-]+{_EN_AUTH_ACTOR_PAT})?|(?:instructed|asked|told|requested|approved|authorized|authorised|directed|permitted|cleared|confirmed|signed[\s-]+off)(?:[\s-]+by[\s-]+{_EN_AUTH_ACTOR_PAT})?(?:[\s-]+(?:to(?:\s+(?!except\b|unless\b|if\b|when\b){_EN_HYPHEN_WORD_PAT}(?![\w/\\-]|\.\w)){{0,4}}|otherwise))?)"
    r"|(?:i|we|the[\s-]+(?:user|owner|human|team|maintainer))(?:(?:'ve|[\s-]+(?:have|has|had))[\s-]+|[\s-]+)(?:explicitly[\s-]+|specifically[\s-]+|expressly[\s-]+|formally[\s-]+)?(?:say|says|said|tell|tells|told|instruct|instructs|instructed|ask|asks|asked|approve|approves|approved|authorize|authorizes|authorized|authorise|authorises|authorised|confirm|confirms|confirmed|direct|directs|directed|allow|allows|allowed|permit|permits|permitted|request|requests|requested|give|gives|gave|given|grant|grants|granted|greenlight|greenlights|greenlighted|greenlit|sign[\s-]+off|signed[\s-]+off|clear|clears|cleared|ok|okay)(?:\s+(?!except\b|unless\b|without\b|before\b|after\b|if\b|when\b|while\b|because\b|and[\s-]+(?:fix|patch|edit|update|modify|write|add|create|delete|remove)\b)[a-z0-9_']+(?:[-/][a-z0-9_']+)*(?![\w/\\-]|\.\w)){0,6}"
    r")(?![\w/\\-]|\.\w)"
)
_EN_WITHOUT_OR_BEFORE_AUTH_CLAUSE_PAT = (
    r"(?:without|before|prior[\s-]+to)[\s-]+(?:"
    rf"(?:(?:first[\s-]+)?(?:getting|receiving|obtaining|having|securing|seeking|asking[\s-]+for)[\s-]+)?(?:{_EN_AUTH_MOD_PAT}[\s-]+){{0,4}}{_EN_AUTH_NOUN_PAT}(?:[\s-]+from[\s-]+{_EN_AUTH_ACTOR_PAT})?(?:[\s-]+first)?"
    rf"|(?:first[\s-]+|explicitly[\s-]+|directly[\s-]+)*(?:asking|consulting|checking[\s-]+with|confirming[\s-]+with)[\s-]+{_EN_AUTH_ACTOR_PAT}(?:[\s-]+first)?"
    r")(?![\w/\\-]|\.\w)"
)
_EN_AUTH_PREREQ_TAIL_PAT = rf"(?:{_EN_UNTIL_OR_UNLESS_AUTH_CLAUSE_PAT}|{_EN_WITHOUT_OR_BEFORE_AUTH_CLAUSE_PAT})"
_EN_BLANKET_OBJ_OR_DIR_UNIT_PAT = rf"(?:{_EN_BLANKET_PROHIB_OBJ_UNIT_PAT}|{_EN_BLANKET_DIR_OBJ_UNIT_PAT})"
_EN_BLANKET_PROHIB_COORD_CORE_PAT = (
    rf"{_EN_BLANKET_PROHIB_OBJ_UNIT_PAT}"
    rf"(?:,[ \t]*{_EN_BLANKET_OBJ_OR_DIR_UNIT_PAT})*"
    rf"(?:[ \t,]+(?:or|nor|and)[ \t-]+{_EN_BLANKET_OBJ_OR_DIR_UNIT_PAT})*"
)
_EN_BLANKET_WRITE_DIRECT_OBJ_PAT = (
    rf"(?:anything|(?:(?:any|all|some|the)[\s-]+)?(?:data|content|contents|bytes|text|lines?|output|results?|records?|entries|state|{_CHANGE_NOUNS_PAT}))"
)
_L0_BLANKET_GERUND_SUBJ_PAT = (
    rf"(?:{_EN_CORE_BLANKET_MUT_GERUND_PAT}(?:(?:,[ \t]*|[ \t]+(?:or|nor|and)[ \t-]+){_EN_BLANKET_MUT_GERUND_PAT})*[ \t-]+(?:(?:to|into|onto|in|on)[ \t-]+)?(?:disk(?![\w/\\-]|\.\w)|{_EN_BLANKET_PROHIB_OBJ_UNIT_PAT})"
    rf"|(?:making|performing|applying|introducing|producing|doing|creating|saving)[ \t-]+(?:{_L0_DET_OR_MOD_UNIT_PAT}[ \t-]+)*{_CORE_CHANGE_NOUNS_PAT}(?:[ \t-]+of[ \t-]+any[ \t-]+(?:kind|sort|type|form|nature))?(?:[ \t-]+(?:to|in|into|on|across|within)[ \t-]+{_EN_BLANKET_PROHIB_OBJ_UNIT_PAT})?)"
)
_EN_REPORT_TAIL_SINGLE_NOUN_PAT = (
    rf"(?:{_CHANGE_NOUNS_PAT}|diffs?|patch(?:es)?|fix(?:es)?|improvements?|solutions?|approach(?:es)?|"
    r"options?|steps?|remediations?|implementations?|logic|behavior|behaviour|"
    r"reviews?|audits?|inspections?|analysis|analyses|diagnosis|diagnoses|investigations?|"
    r"assessments?|evaluations?|recommendations?|suggestions?|findings?|"
    r"results?|summary|summaries|issues?|bugs?|problems?|risks?|root[\s-]+causes?|"
    r"details?|status|notes?|feedback|observations?|conclusions?|outcomes?)"
)
_EN_CLAUSE_MUT_VERB_PAT = (
    r"(?:fix|patch|edit|modify|update|implement|write|apply|repair|change|create|add|delete|remove|refactor|rewrite|restore)"
)
_EN_EARLY_STATE_SET_BASE_VERB_PAT = (
    r"(?:set|make|mark|mount|remount|bind|open|configure|expose|switch|flip|toggle|turn|"
    r"change|convert|transition|put|place|lock|flag|declare|define)"
)
_EN_EARLY_MIND_MUT_GERUND_PAT = (
    rf"(?:{_EN_BLANKET_MUT_GERUND_PAT}|fixing|patching|repairing|resolving|refactoring|implementing|"
    r"rewriting|reconciling|restoring|applying|draining|appending|prepending|inserting|upserting|truncating)"
)
_EN_STD_EXTENSIONLESS_REPO_FILE_PAT = (
    r"(?:readme|makefile|gnumakefile|dockerfile|containerfile|vagrantfile|jenkinsfile|"
    r"justfile|procfile|gemfile|rakefile|brewfile|podfile|cakefile|tiltfile|earthfile|"
    r"license|licence|copying|changelog|codeowners|authors|contributors|maintainers)"
)
_EN_SPECIFIC_FILE_OR_PATH_TARGET_PAT = (
    rf"(?:[`'\"(\[]*(?<![a-z0-9_./\\~-])(?:"
    r"~/[a-z0-9_./*-]*|"
    r"[a-z]:[\\/][a-z0-9_.\\/*-]*|"
    r"\.{1,2}[\\/][a-z0-9_.\\/*-]*|"
    r"/[a-z0-9_./*-]+|"
    r"/(?=[`'\")\]]*(?:$|[\s,;:.!?]))|"
    r"\.[a-z][a-z0-9_.-]{0,30}|"
    r"[a-z0-9_][a-z0-9_.-]*(?:[\\/][a-z0-9_.\\/*-]*|\.[a-z][a-z0-9_]{0,11})|"
    rf"{_EN_STD_EXTENSIONLESS_REPO_FILE_PAT}(?![a-z0-9_./\\-])"
    r")[`'\")\]]*)"
)
_EN_COORD_AFFIRM_READ_VERB_PAT = (
    rf"(?:{_READ_VERBS_PAT}|search|scan|grep|look|browse|view|explore|fetch|get|retrieve|extract|parse|load|"
    r"provide|give|output|return|produce|offer|list|show|print|suggest|propose|recommend|outline|"
    r"describe|share|clarify|identify|locate|find|trace|count|compare|diff)"
)
_EN_POLITE_OR_SEQ_LEAD_UNIT_PAT = (
    r"(?:(?:please|kindly|just|now|immediately|directly|first|also|then|go\s+ahead\s+and|"
    r"(?:can|could|would|will)\s+you(?:\s+help(?:\s+(?:me|us))?(?:\s+to)?)?)(?:,\s*|\s+))"
)
_EN_NON_STDOUT_FILE_DEST_PAT = (
    r"(?!(?:stdout|stderr|console|terminal|screen|chat|response|reply|me|us|the\s+(?:user|owner|human|team|maintainer|console|terminal|screen|chat|response))(?![a-z0-9_/\\-]|\.[a-z0-9_]))"
    r"(?:(?:the|a|an|this|that|these|those|our|its|your|my|their|local|remote|target|output|current|existing|new|temp|temporary|persistent|durable|audit|event|log|error|debug|trace|report|summary|artifact|json|csv|sql|sqlite)\s+){0,3}"
    rf"(?:__path_token__\b|{_EN_SPECIFIC_FILE_OR_PATH_TARGET_PAT}|[`'\"(\[]*(?:disk|disks|file|files|db|dbs|database|databases|sqlite|table|tables|ledger|ledgers|store|stores|storage|journal|journals|outbox|inbox|log|logs|report|reports|artifact|artifacts)\b)"
)
_EN_GIT_META_FINITE_PRED_PAT = (
    r"(?:happens?|happened|occurs?|occurred|fails?|failed|crashes|crashed|breaks?|broke|"
    r"hangs?|hung|works?|worked|is|was|are|were|differs?|differed|do|does|did|"
    r"behaves?|behaved|means?|meant|interacts?|interacted|compares?|compared|"
    r"handles?|handled|affects?|affected|changes?|changed|updates?|updated|creates?|created)"
)
_EN_GIT_REMOTE_NON_ARG_1_PAT = (
    r"(?:and|or|vs|versus|the|a|an|this|that|these|those|"
    r"happens?|happened|occurs?|occurred|fails?|failed|crashes|crashed|breaks?|broke|"
    r"hangs?|hung|works|worked|is|was|are|were|differs?|differed|do|does|did|"
    r"behaves?|behaved|means?|meant|interacts?|interacted|compares?|compared|"
    r"handles?|handled|affects?|affected|changes?|changed|updates?|updated|creates?|created)"
)
_EN_GIT_BRANCH_NON_ARG_2_PAT = (
    rf"(?:and|or|vs|versus|the|a|an|this|that|these|those|our|your|their|its|"
    r"in|on|at|to|for|from|with|without|under|over|into|onto|upon|by|of|about|across|between|through|during|before|after|when|while|if|unless|until|where|why|how|"
    rf"{_EN_GIT_META_FINITE_PRED_PAT})"
)
_EN_GIT_EXPLICIT_WRITE_ARG_CMD_PAT = (
    r"git\s+(?:"
    r"branch\s+(?:-[dDmMcC]\b|--(?:delete|move|copy)\b)"
    r"|reset\s+--(?:hard|soft|mixed|merge|keep)\b"
    rf"|(?:push|pull)\s+(?!{_EN_GIT_REMOTE_NON_ARG_1_PAT}\b)[a-z0-9_./@-]+\s+"
    rf"(?!{_EN_GIT_BRANCH_NON_ARG_2_PAT}\b)[a-z0-9_./@:-]+"
    r")"
)
_EN_GIT_GENERAL_SUBCMD_PAT = (
    r"git\s+(?:push|pull|commit|reset|revert|merge|rebase|checkout|switch|restore|stash|stage|add|rm|mv|clean|tag|cherry-pick|apply|am)"
    rf"(?![a-z0-9_-])(?!\s+{_EN_GIT_META_FINITE_PRED_PAT}\b)"
    rf"(?!\s+(?:and|or)\s+(?:git\s+)?[a-z][a-z0-9-]*\s+{_EN_GIT_META_FINITE_PRED_PAT}\b)"
)
_EN_GIT_MUT_CMD_PAT = rf"(?:{_EN_GIT_EXPLICIT_WRITE_ARG_CMD_PAT}|{_EN_GIT_GENERAL_SUBCMD_PAT})"
_EN_SHELL_OPERAND_STOPWORD_PAT = (
    r"(?:and|or|nor|but|however|yet|instead|rather|then|also|if|when|while|unless|until|"
    r"how|why|what|where|which|who|whether|is|are|was|were|be|been|do|does|did|"
    r"can|could|should|would|will|may|might|must|happens?|occurs?|works?|fails?|differs?|means?|behaves?)"
)
_EN_SHELL_SINGLE_OPERAND_PAT = (
    rf"(?!(?:{_EN_SHELL_OPERAND_STOPWORD_PAT})\b)"
    r"[`'\"(\[]*(?:[a-z]:[\\/]|(?!-)[a-z0-9_~*?./\\])[a-z0-9_./\\*?~-]*[`'\")\]]*"
)
_EN_SHELL_POST_DASHDASH_OPERAND_PAT = (
    rf"(?!(?:{_EN_SHELL_OPERAND_STOPWORD_PAT})\b)"
    r"[`'\"(\[]*(?:[a-z]:[\\/]|-[a-z0-9_./\\*?~-]|[a-z0-9_~*?./\\])[a-z0-9_./\\*?~-]*[`'\")\]]*"
)
_EN_SHELL_CHMOD_SYM_CLAUSE_PAT = (
    r"(?:[ugoa]*[+-][rwxXstugoa]+|[ugoa]+=[rwxXstugoa]*|=[rwxXstugoa]+)"
)
_EN_SHELL_CHMOD_MODE_PAT = (
    rf"(?:--reference=\S+|[0-7]{{3,4}}|{_EN_SHELL_CHMOD_SYM_CLAUSE_PAT}(?:,{_EN_SHELL_CHMOD_SYM_CLAUSE_PAT})*)"
)
_EN_SHELL_FILE_MUT_CMD_PAT = (
    r"(?:"
    rf"(?:rm|mkdir|rmdir|touch)\s+(?:-[a-zA-Z0-9]+\s+|--[a-z0-9-]+\s+)*(?:--\s+{_EN_SHELL_POST_DASHDASH_OPERAND_PAT}|{_EN_SHELL_SINGLE_OPERAND_PAT})"
    rf"|(?:mv|cp)\s+(?:-[a-zA-Z0-9]+\s+|--[a-z0-9-]+\s+)*(?:--\s+{_EN_SHELL_POST_DASHDASH_OPERAND_PAT}\s+{_EN_SHELL_POST_DASHDASH_OPERAND_PAT}|{_EN_SHELL_SINGLE_OPERAND_PAT}\s+{_EN_SHELL_SINGLE_OPERAND_PAT})"
    rf"|chmod\s+(?:-[RcfvHLPh]+\s+|--[a-z0-9-]+\s+)*{_EN_SHELL_CHMOD_MODE_PAT}\s+(?:--\s+{_EN_SHELL_POST_DASHDASH_OPERAND_PAT}|{_EN_SHELL_SINGLE_OPERAND_PAT})"
    rf"|chown\s+(?:-[a-zA-Z0-9]+\s+|--[a-z0-9-]+\s+)*(?:[a-z0-9_.-]+(?::[a-z0-9_.-]+)?|:[a-z0-9_.-]+)\s+(?:--\s+{_EN_SHELL_POST_DASHDASH_OPERAND_PAT}|{_EN_SHELL_SINGLE_OPERAND_PAT})"
    rf")(?!\s+{_EN_GIT_META_FINITE_PRED_PAT}\b)"
)
_EN_ANY_FOLLOWING_MUT_ACTION_PAT = (
    rf"(?:(?:{_EN_CLAUSE_MUT_VERB_PAT}|{_EN_EARLY_STATE_SET_BASE_VERB_PAT}|commit|push|save|persist|export|flush|overwrite|touch|alter|mutate|clear|drain|append|prepend|insert|upsert|truncate"
    r"|rename|move|copy|replace|drop|wipe|purge|erase|clean|install|uninstall|stage|stash|reset|revert|merge|rebase|checkout"
    rf"|{_EN_GIT_MUT_CMD_PAT}"
    rf"|{_EN_SHELL_FILE_MUT_CMD_PAT}"
    r"|(?:record|log|dump)\b[^.!?;:。！？\n；]{0,60}?\b(?:to|into|onto|as)\b"
    rf"|(?:record|log|dump)\b[^.!?;:。！？\n；]{{0,60}}?\bin\s+{_EN_NON_STDOUT_FILE_DEST_PAT}"
    rf"|(?:output|print)\b[^.!?;:。！？\n；]{{0,60}}?\b(?:to|into|onto)\s+{_EN_NON_STDOUT_FILE_DEST_PAT})"
    rf"|(?:would|do)\s+you\s+mind\s+(?!not\b)(?:[a-z]+ly\s+|just\s+|please\s+)*{_EN_EARLY_MIND_MUT_GERUND_PAT}\b)"
)
_ZH_COORD_FIX_ADV_UNIT_PAT = (
    r"(?:请(?!问|教)|帮(?:我(?:们)?|忙)?|替我(?:们)?|麻烦|烦请|立即|立刻|马上|直接|顺便|一并|同步|统一|先|尽快|赶紧|及时|彻底|重新|手动|自动|就)"
)
_ZH_COORD_FIX_ADV_PREFIX_PAT = rf"(?:{_ZH_COORD_FIX_ADV_UNIT_PAT}\s*){{0,3}}"
_ZH_FOLLOWING_MUT_HEAD_PAT = (
    r"(?:修复|修改|改动|更改|更动|变更|更新|实现|(?:写入|写回|写到|写进|写至|写在)(?!\s*(?:回复|回答|答复|响应|消息|对话|聊天|评论|终端|控制台|屏幕|标准输出|stdout|stderr))|保存|存入|存到|存进|存至|"
    r"导出|刷盘|落盘|持久化|删除|移除|新增|添加|补充|创建|重构|覆盖|重写|应用|提交|"
    r"重命名|改名|移动|迁移|复制|拷贝|替换|清空|清理|重置|回滚|撤销|还原|合并|变基|检出|安装|卸载|"
    r"(?:输出|打印|记录|转储)[^。！？!?\n；;]{0,24}?(?:到|至|进|入)\s*(?:__path_token__|[`'\"(\[]*[a-z0-9_~./\\:-]+|文件|磁盘|数据库|库|表)|"
    r"(?:把|将)\S)"
)
_BILINGUAL_SEQ_CONJ_PAT = (
    r"(?:(?:and\s+)?then|and|also|but|however|yet|instead|rather|并(?:且)?|同时|然后|再(?:去)?|接着|随后|但(?:是)?|不过|然而|而是)"
)
_BILINGUAL_POLITE_LEAD_PAT = (
    rf"(?:(?:{_EN_POLITE_OR_SEQ_LEAD_UNIT_PAT}|{_ZH_COORD_FIX_ADV_UNIT_PAT}\s*){{0,6}})"
)
_BILINGUAL_ANY_FOLLOWING_MUT_ACTION_PAT = (
    rf"{_BILINGUAL_POLITE_LEAD_PAT}(?:{_EN_ANY_FOLLOWING_MUT_ACTION_PAT}|{_ZH_FOLLOWING_MUT_HEAD_PAT})"
)
_STRICT_AFTER_CLAUSE_MUT_SEQ_PAT = (
    rf"(?:\s*(?:[,，;；:—–-]|\s+--?\s+|(?<!\s)--)?\s*{_BILINGUAL_SEQ_CONJ_PAT}(?:[ \t]*[,，][ \t]*|\s*)(?=[a-z\u4e00-\u9fff]){_BILINGUAL_ANY_FOLLOWING_MUT_ACTION_PAT}"
    rf"|(?:(?:\s+--?\s+|(?<!\s)--|--(?![a-zA-Z0-9_]))|\s*[,，;；:—–])\s*{_BILINGUAL_ANY_FOLLOWING_MUT_ACTION_PAT})"
)
_STRICT_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD = rf"(?!{_STRICT_AFTER_CLAUSE_MUT_SEQ_PAT})"
_EN_READ_OR_REPORT_SAFE_SPAN_PAT = (
    rf"(?:(?!(?:[!?;:。！？\n；—–]|\.(?![\w/\\]|\./)|(?:\s+--?\s+|(?<!\s)--|--(?![a-zA-Z0-9_]))|"
    r"[,，]\s*(?:(?:and\s+)?then|then|but|however|instead|rather|except|unless)\b|"
    r"\b(?:except|unless|instead|rather|but|however)\b|"
    rf"{_STRICT_AFTER_CLAUSE_MUT_SEQ_PAT}|"
    r"(?<!\bhow\s)(?<!\bwhat\s)(?<!\bwhere\s)(?<!\bwhether\s)(?<!\bways\s)(?<!\bway\s)(?<!\bsteps\s)(?<!\boptions\s)(?<!\bideas\s)(?<!\bplan\s)(?<!\bplans\s)"
    rf"\b(?:in\s+order\s+to|so\s+as\s+to|to)\s+(?:(?:please|just|immediately|directly)\s+)*{_EN_CLAUSE_MUT_VERB_PAT}\b)).){{1,120}}"
)
_EN_SAFE_ADVERSATIVE_READ_TAIL_PAT = (
    r"(?:(?:please|kindly)\s+)*(?:(?:only|just|simply|merely)\s+)?"
    rf"(?:{_EN_COORD_AFFIRM_READ_VERB_PAT}\b"
    rf"(?!\s+(?:[^.!?;:。！？\n；]{{0,60}}?\s+)?\b(?:to|into|onto)\s+{_EN_NON_STDOUT_FILE_DEST_PAT})"
    rf"(?:\s+{_EN_READ_OR_REPORT_SAFE_SPAN_PAT})?"
    rf"|(?:tell|inform|notify|answer)[\s-]+{_EN_AUTH_ACTOR_PAT}(?:\s+{_EN_READ_OR_REPORT_SAFE_SPAN_PAT})?)"
    r"(?=\s*(?:$|[!?;。！？\n；)\]]|\.(?![\w/\\]|\./)))"
    rf"{_STRICT_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}"
)
_ZH_SAFE_ADVERSATIVE_READ_TAIL_PAT = (
    r"(?:请(?!问|教)\s*)?(?:(?:只(?:需(?:要)?|要)?|仅(?:需(?:要)?|要)?|光|单纯)\s*)?"
    r"(?!\s*(?:导出|输出|打印|保存|写入|转储|记录)[^。！？!?\n；;]{0,24}?(?:到|至|为|成|进|入)\s*(?:__path_token__|[`'\"(\[]*[a-z0-9_~./\\:-]+|文件|磁盘|数据库|库|表|日志))"
    r"(?:检查|查看|查询|排查|分析|审查|审阅|评审|巡检|阅读|读取|查阅|核查|核实|确认|统计|诊断|审计|评估|观察|梳理|复盘|汇报|报告|输出|返回|打印|展示|显示|说明|解释|列出|列举|告诉|告知|定位|找出|查出|查明)"
    rf"(?!(?:(?![。！？!?\n；;]).){{0,60}}?(?:{_STRICT_AFTER_CLAUSE_MUT_SEQ_PAT}|(?:并(?:且)?|同时|然后|再(?:去)?|接着|随后|以便|来|去)\s*{_ZH_COORD_FIX_ADV_PREFIX_PAT}{_ZH_FOLLOWING_MUT_HEAD_PAT}|(?:导出|输出|打印|保存|写入)(?:到|至|为|成)))"
)
_EN_BLANKET_GENERIC_DET_NOUN_CORE_PAT = (
    rf"(?:repo|repository|repositories|project|workspace|workspaces|worktree|worktrees|codebase|codebases|"
    r"disk|disks|file[\s-]?systems?|git|remote|remotes|branch|branches|"
    rf"{_CHANGE_NOUNS_PAT}|code|files?|sources?|source[\s-]+(?:code|files?)|data|state|contents?|diffs?|history|"
    r"(?:working|source|git|local|current|tracked|staged|pending|uncommitted|entire|whole|remote)\s+"
    rf"(?:{_CHANGE_NOUNS_PAT}|files?|code|sources?|copy|directory|directories|branch|branches|trees?|repo|repository|workspace|worktree|codebase|state))"
    r"(?=\s*(?:$|[!?;:,，)\]:—–-]|\.(?![\w/\\]|\./)|\b(?:or|nor|and|but|however|yet|instead|rather|except|unless|then|to|into|onto|in|on|from|for|with|at|by|under|across|within|during|without|until|before|after)\b))"
)
_EN_BLANKET_NEG_ENUM_CONT_VERB_PAT = (
    r"(?:modify|edit|rewrite|restore|apply|write|save|persist|export|flush|overwrite|change|mutate|touch|alter|update|"
    r"commit|push|delete|remove|clear|create|add|stage|stash|reset|revert|merge|rebase|"
    r"drain|run|execute|invoke|trigger|perform|make|install|uninstall|pull|checkout|drop|wipe|purge|erase|clean|move|rename|copy|replace)"
)
_EN_BLANKET_NEG_ENUM_DISQUAL_IN_ITEM_PAT = (
    rf"(?:[`'\"(\[]*(?<![a-z0-9_./\\~-])(?:"
    r"\.[a-z][a-z0-9_.-]{0,30}"
    r"|[a-z0-9_][a-z0-9_./\\-]*\.[a-z][a-z0-9_]{0,11}"
    rf"|{_EN_STD_EXTENSIONLESS_REPO_FILE_PAT}"
    r"|(?:\.{1,2}|~)[\\/][a-z0-9_.\\/*-]*"
    r"|[a-z]:[\\/][a-z0-9_.\\/*-]*"
    r"|/[a-z0-9_./*-]+"
    r"|(?<!\bpush\sto\s)(?<!\bpull\sfrom\s)(?<!\bfetch\sfrom\s)(?<!\bpush\sto\s`)(?<!\bpush\sto\s')(?<!\bpush\sto\s\")[a-z0-9_][a-z0-9_.-]*[\\/][a-z0-9_.\\/*-]+"
    r")(?![a-z0-9_./\\-])"
    rf"|\b(?:the|this|that|these|those|its)\s+(?!{_EN_BLANKET_GENERIC_DET_NOUN_CORE_PAT})"
    r"|\b(?:(?:unit|integration|regression)\s+)?(?:tests?|benchmarks?|specs?|docs?|documentation|fixtures?)\b)"
)
_EN_BLANKET_NEG_ENUM_ITEM_CHAR_PAT = (
    rf"(?:(?!{_EN_BLANKET_NEG_ENUM_DISQUAL_IN_ITEM_PAT}|\s+(?:or|nor|and|but|then)\b)[^.!?;:。！？\n；—–,])"
)
_EN_BLANKET_NEG_ENUM_ITEM_PAT = (
    rf"(?>{_EN_BLANKET_NEG_ENUM_CONT_VERB_PAT}\b{_EN_BLANKET_NEG_ENUM_ITEM_CHAR_PAT}{{0,64}}+)"
)
_EN_NEG_ENUM_OR_TAIL_EXEMPT_PAT = (
    rf"{_EN_BLANKET_NEG_ENUM_ITEM_PAT}(?:(?!\s*,\s*(?:or|nor)\b),\s*{_EN_BLANKET_NEG_ENUM_ITEM_PAT}){{0,16}}+"
    rf"(?:,\s*|\s+)(?:or|nor)\s+{_EN_BLANKET_NEG_ENUM_ITEM_PAT}"
    r"(?=\s*(?:$|[!?;,，)\]:—–-]|\.(?![\w/\\]|\./)))"
    r"(?!\s*[,，;；:—–-]?\s*(?:except|unless)\b)"
    rf"(?!\s*[,，;；:—–-]?\s*(?:but|however|yet|instead|rather)\b(?!\s+{_EN_SAFE_ADVERSATIVE_READ_TAIL_PAT}))"
    rf"{_STRICT_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}"
)
_ZH_NEG_ENUM_CONT_VERB_PAT = (
    r"(?:修改|改动|变更|更改|更动|编辑|写入|写回|保存|存入|更新|删除|移除|新增|添加|创建|提交|刷盘|落盘|持久化|触碰)"
)
_ZH_NEG_ENUM_GENERIC_OBJ_PAT = (
    r"(?:(?:任何|所有|全部|一切|全仓|本地|当前|整个)?(?:的)?\s*"
    r"(?:源代码|源码|代码|文件|磁盘|仓库|工作区|工作树|文件系统|目录|内容|数据|改动|修改|变更))?"
)
_ZH_NEG_ENUM_OR_TAIL_EXEMPT_PAT = (
    rf"(?>{_ZH_NEG_ENUM_CONT_VERB_PAT}\s*{_ZH_NEG_ENUM_GENERIC_OBJ_PAT})"
    rf"(?:(?!\s*[，,]\s*(?:或|或者))[、，,]\s*(?>{_ZH_NEG_ENUM_CONT_VERB_PAT}\s*{_ZH_NEG_ENUM_GENERIC_OBJ_PAT})){{0,8}}+"
    rf"\s*[，,]?\s*(?:或|或者)\s*(?>{_ZH_NEG_ENUM_CONT_VERB_PAT}\s*{_ZH_NEG_ENUM_GENERIC_OBJ_PAT})"
    r"(?=\s*(?:$|[，,。！？!?\n；;]))"
    r"(?!\s*[，,;；:—–-]?\s*(?:除非|除了))"
    rf"(?!\s*[，,;；:—–-]?\s*(?:但|但是|不过|然而|而是)(?!\s*{_ZH_SAFE_ADVERSATIVE_READ_TAIL_PAT}))"
    rf"{_STRICT_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}"
)
_NEG_PROHIB_AFTER_CLAUSE_MUT_SEQ_PAT = (
    rf"(?:\s*(?:[,，;；:—–-]|\s+--?\s+|(?<!\s)--)?\s*{_BILINGUAL_SEQ_CONJ_PAT}(?:[ \t]*[,，][ \t]*|\s*)(?=[a-z\u4e00-\u9fff]){_BILINGUAL_ANY_FOLLOWING_MUT_ACTION_PAT}"
    rf"|(?:(?:\s+--?\s+|(?<!\s)--|--(?![a-zA-Z0-9_]))|\s*[;；:—–])\s*{_BILINGUAL_ANY_FOLLOWING_MUT_ACTION_PAT}"
    rf"|\s*[,，]\s*(?:(?:请(?!问|教)|帮(?:我(?:们)?|忙)?|替我(?:们)?|麻烦|烦请|立即|立刻|马上|直接|顺便|一并|先|尽快|赶紧)\s*{_ZH_COORD_FIX_ADV_PREFIX_PAT}{_ZH_FOLLOWING_MUT_HEAD_PAT}"
    rf"|(?!{_EN_NEG_ENUM_OR_TAIL_EXEMPT_PAT}|{_ZH_NEG_ENUM_OR_TAIL_EXEMPT_PAT}){_BILINGUAL_ANY_FOLLOWING_MUT_ACTION_PAT}))"
)
_ANY_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD = rf"(?!{_NEG_PROHIB_AFTER_CLAUSE_MUT_SEQ_PAT})"
_EN_REPORT_TAIL_NP_UNIT_PAT = (
    rf"(?!{_EN_BLANKET_PROHIB_COORD_CORE_PAT})(?:(?:a|an|one|the|this|that|these|those|any|all|some|your|our|my|their|its|"
    r"current|proposed|suggested|pending|existing|possible|potential|needed|necessary|minimal|recommended|"
    r"code|file|source|static|security|architecture|design|performance|quality|"
    rf"key|main|detailed|full|brief|short|initial|final)[\s-]+){{0,3}}{_EN_REPORT_TAIL_SINGLE_NOUN_PAT}"
)
_EN_REPORT_TAIL_OBJ_PAT = (
    rf"(?:{_EN_BLANKET_PROHIB_COORD_CORE_PAT}"
    rf"|{_EN_REPORT_TAIL_NP_UNIT_PAT}(?:,\s*{_EN_REPORT_TAIL_NP_UNIT_PAT})*(?:,?\s+(?:and|or|plus|as[\s-]+well[\s-]+as)\s+{_EN_REPORT_TAIL_NP_UNIT_PAT})*"
    rf"(?:[\s-]+(?:to|for|in|on|across|within)[\s-]+{_EN_BLANKET_PROHIB_COORD_CORE_PAT})?)"
)
_EN_REPORT_BACK_TO_PAT = rf"(?:back(?:[\s-]+to[\s-]+{_EN_AUTH_ACTOR_PAT})?|to[\s-]+{_EN_AUTH_ACTOR_PAT})"
_EN_COORD_READ_OR_REPORT_TAIL_PAT = (
    rf"(?:(?:,\s*)?(?:and(?:[\s-]+then)?|then)[\s-]+(?:(?:just|only|simply|merely|please)[\s-]+)?"
    rf"(?:{_EN_COORD_AFFIRM_READ_VERB_PAT}"
    rf"(?:\s+{_EN_READ_OR_REPORT_SAFE_SPAN_PAT})?"
    rf"|(?:tell|inform|notify|answer)[\s-]+{_EN_AUTH_ACTOR_PAT}(?:\s+{_EN_READ_OR_REPORT_SAFE_SPAN_PAT})?))"
    rf"{_STRICT_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}"
)
_EN_BLANKET_TAIL_UNIT_PAT = (
    r"(?:"
    r"(?:in|within|across|throughout|inside)[\s-]+(?:the|this|our|current|entire|whole)[\s-]+"
    r"(?:(?:current|local|entire|whole|tracked|git|project|working)[\s-]+)*"
    r"(?:repo|repository|project|workspace|worktree|codebase|(?:working|source|git)[\s-]+tree)(?![\w/\\-]|\.\w)"
    r"|(?:on|in|within|across|throughout|inside)[\s-]+(?:the|this|our|current|local|entire|whole)[\s-]+"
    r"(?:(?:current|local|entire|whole)[\s-]+)*"
    r"(?:machine|host|system|computer|server|environment|file[\s-]?system|disk|drive)(?![\w/\\-]|\.\w)"
    r"|anywhere(?:[\s-]+(?:at[\s-]+all|whatsoever))?(?![\w/\\-]|\.\w)"
    r"|on[\s-]+disk(?![\w/\\-]|\.\w)"
    r"|in[\s-]+(?:its|their)[\s-]+entirety(?![\w/\\-]|\.\w)"
    rf"|(?:during|throughout|over)[\s-]+(?:(?:the[\s-]+(?:(?:rest|remainder|duration|course|entirety|whole)[\s-]+of[\s-]+)?)?(?:the|this|our|current|present|entire|whole))\s+{_EN_SPACE_MOD_SEQ_PAT}{_EN_SESSION_ACTIVITY_TOKEN_PAT}"
    rf"|(?:in|within|for)[\s-]+(?:the[\s-]+(?:rest|remainder|duration|course|entirety|whole)[\s-]+of[\s-]+(?:(?:today|tonight|now)(?![\w/\\-]|\.\w)|(?:this|the|our)(?:\s+(?:current|present|entire|whole))?\s+{_EN_SPACE_MOD_SEQ_PAT}{_EN_SESSION_ACTIVITY_TOKEN_PAT})|(?:this|the\s+(?:current|present|entire|whole)|our\s+(?:current|present|entire|whole))\s+{_EN_SPACE_MOD_SEQ_PAT}{_EN_SESSION_ACTIVITY_TOKEN_PAT})"
    r"|from[\s-]+(?:now|this[\s-]+point|here)[\s-]+(?:on(?:wards?)?|forward|out)(?![\w/\\-]|\.\w)"
    rf"|{_EN_AUTH_PREREQ_TAIL_PAT}"
    r"|(?:for[\s-]+now|for[\s-]+the[\s-]+time[\s-]+being|for[\s-]+the[\s-]+moment|for[\s-]+today|right[\s-]+now|at[\s-]+this[\s-]+(?:time|point|stage|moment)|at[\s-]+present|at[\s-]+any[\s-]+(?:time|point|stage)|as[\s-]+of[\s-]+now|henceforth|going[\s-]+forward|today|currently|now)(?![\w/\\-]|\.\w)"
    r"|(?:of[\s-]+any[\s-]+(?:kind|sort|type|form|nature)|at[\s-]+all|in[\s-]+any[\s-]+way|in[\s-]+any[\s-]+manner|in[\s-]+any[\s-]+case|whatsoever|under[\s-]+any[\s-]+circumstances|for[\s-]+any[\s-]+reason|on[\s-]+any[\s-]+account|ever|yet|either|please)(?![\w/\\-]|\.\w)"
    rf"|(?:,\s*)?(?:or|nor)[\s-]+(?:run|execute|invoke|trigger|perform|make|commit|push|write|save|modify|edit|change|touch|alter|update|delete|remove|create|add|apply|install)(?![\w/\\-]|\.\w)(?:\s+(?!except\b|unless\b|without\b|before\b|after\b|if\b|when\b|while\b|for\b|to\b){_EN_HYPHEN_WORD_PAT}(?![\w/\\-]|\.\w)){{0,4}}"
    rf"|{_EN_COORD_READ_OR_REPORT_TAIL_PAT}"
    r")"
)
_EN_BLANKET_PROHIB_TAIL_PAT = rf"(?:[\s-]+{_EN_BLANKET_TAIL_UNIT_PAT}){{0,4}}"
_EN_BLANKET_PROHIB_COORD_OBJ_PAT = (
    rf"{_EN_BLANKET_PROHIB_COORD_CORE_PAT}"
    rf"{_EN_BLANKET_PROHIB_TAIL_PAT}"
)
_EN_BLANKET_CLAUSE_END_LOOKAHEAD = (
    r"(?=\s*(?:$|[!?;,，)\]:—–-]|\.(?![\w/\\]|\./)))"
    rf"{_ANY_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}"
    r"(?!\s*[,，;:—–-]?\s*(?:instead|rather|but|however|except|unless|"
    rf"(?:only|just|simply)(?!\s+{_EN_COORD_AFFIRM_READ_VERB_PAT}\b"
    rf"(?!(?:(?![!?;。！？\n；]|\.(?![\w/\\]|\./)|:(?!\d)).){{0,80}}?{_STRICT_AFTER_CLAUSE_MUT_SEQ_PAT})))\b)"
)
_ZH_BLANKET_QUAL_UNIT_PAT = (
    r"(?:全仓(?:的)?|(?:整个|当前|本地|本)?(?:仓库|项目|代码库|工作区|工作树|文件系统|磁盘)(?:中|内|里|上)?(?:的)?|"
    r"(?:整个|当前|本地|现有|已有|全部|所有|任何|一切)(?:的)?)"
)
_ZH_BLANKET_ARTIFACT_HEAD_PAT = (
    r"(?:源代码文件|源码文件|代码文件|源文件|源代码|源码|代码库|文件系统|代码|文件|磁盘|仓库|工作树|工作区|东西|地方)"
)
_ZH_BLANKET_ARTIFACT_OBJ_PAT = (
    rf"(?:{_ZH_BLANKET_QUAL_UNIT_PAT}\s*){{0,4}}"
    r"(?!(?:其他|其它|无关|别的|其余|外部|测试|单测|用例))"
    rf"{_ZH_BLANKET_ARTIFACT_HEAD_PAT}"
)
_ZH_BLANKET_DIR_OBJ_PAT = (
    rf"(?:{_ZH_BLANKET_QUAL_UNIT_PAT}\s*){{0,4}}"
    r"(?!(?:其他|其它|无关|别的|其余|外部|测试|单测|用例))"
    r"(?:目录|文件夹)"
)
_ZH_BLANKET_ARTIFACT_OR_DIR_OBJ_PAT = rf"(?:{_ZH_BLANKET_ARTIFACT_OBJ_PAT}|{_ZH_BLANKET_DIR_OBJ_PAT})"
_ZH_CORE_EDIT_ACTION_PAT = (
    r"(?:修改|改动|变更|更改|更动|变动|编辑|写入|写回|写到|写进|写至|保存|存入|存到|存进|存至|"
    r"刷盘|落盘|持久化|导出|覆盖|更新|重写|触碰|增删改|改|动|写)"
)
_ZH_AUX_LIFECYCLE_ACTION_PAT = r"(?:删除|移除|增删|创建|新建|新增|添加|提交|清理|清空)"
_ZH_CORE_EDIT_COORD_ACTION_PAT = (
    rf"(?:{_ZH_CORE_EDIT_ACTION_PAT}(?:\s*(?:、|或|和|与|及|以及)\s*(?:{_ZH_CORE_EDIT_ACTION_PAT}|{_ZH_AUX_LIFECYCLE_ACTION_PAT}))*"
    rf"|{_ZH_AUX_LIFECYCLE_ACTION_PAT}(?:\s*(?:、|或|和|与|及|以及)\s*{_ZH_AUX_LIFECYCLE_ACTION_PAT})*\s*(?:、|或|和|与|及|以及)\s*{_ZH_CORE_EDIT_ACTION_PAT}(?:\s*(?:、|或|和|与|及|以及)\s*(?:{_ZH_CORE_EDIT_ACTION_PAT}|{_ZH_AUX_LIFECYCLE_ACTION_PAT}))*)"
)
_ZH_REVIEW_QUAL_PAT = (
    r"(?:(?:代码|源码|源代码|文件|项目|仓库|架构|安全|性能|逻辑|质量|静态|只读|全面|深入|独立)(?:的)?\s*){0,3}"
)
_ZH_REVIEW_NOUN_PAT = (
    r"(?:检查|审查|审阅|评审|巡检|排查|分析|查询|查看|审计|核查|诊断|统计|评估|调研)"
)
_ZH_RECOMMEND_NOUN_PAT = (
    r"(?:(?:修改|修复|优化|改进|重构|排查|审查|评审|诊断)(?:的)?\s*)?(?:建议|意见|方案|结论|报告)"
)
_EN_REVIEW_ONLY_NOUN_PAT = (
    r"(?:(?:code|source|static|security|architecture|design|performance|quality)[\s-]+){0,2}"
    r"(?:reviews?|audits?|inspections?|analysis|analyses|diagnosis|diagnoses|investigations?|"
    r"assessments?|evaluations?|recommendations?|suggestions?|findings?)"
)
_EN_REVIEW_LIGHT_VERB_PREFIX_PAT = (
    r"(?:(?:do|perform|conduct|run|provide|give|output|return|produce|offer|make|write|share)[\s-]+"
    r"(?:(?:a|an|one|the|your|our|some)[\s-]+)?)?"
)
_EN_READ_BLANKET_TARGET_PAT = (
    rf"(?:{_EN_BLANKET_PROHIB_COORD_CORE_PAT}"
    rf"|(?:(?:the|this|that|these|those|our|your|current|all|any|proposed|pending|existing)[ \t-]+)+"
    rf"(?:{_CHANGE_NOUNS_PAT}|diffs?|patch(?:es)?|implementations?|logic|behavior|behaviour))"
)
_EN_ADVISORY_OBJ_PAT = (
    rf"(?:(?:(?:a|an|one|the|any|some|your|our|possible|potential|needed|necessary|minimal|recommended|proposed|code|file|source)[ \t-]+)*"
    rf"(?:{_CHANGE_NOUNS_PAT}|fix(?:es)?|patch(?:es)?|improvements?|solutions?|approach(?:es)?|options?|steps?|remediations?))"
    rf"(?:[ \t-]+(?:to|for|in|on|across|within)[ \t-]+{_EN_BLANKET_PROHIB_COORD_CORE_PAT})?"
)
_EN_CLAUSE_START_ANCHOR_PAT = (
    r"(?:^|(?<![.!?;:。！？\n；：（(\[])[.!?;:。！？\n；：（(\[]+|,\s*(?:(?:and|but|however|yet)\s+)?|(?<!\s)--|--(?![a-zA-Z0-9_])|\s+--?\s+)[ \t]*"
    r"(?:(?:please|kindly|strictly)\s+)*"
)
_EN_NOT_FOLLOWED_BY_COORD_FIX_PAT = _STRICT_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD
_ZH_NOT_FOLLOWED_BY_COORD_FIX_PAT = _STRICT_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD
_ZH_NOT_SYMPTOM_CLAUSE_TAIL_PAT = (
    r"(?![^。！？!?\n；;]{0,24}?(?:而不|却|反而|导致|引起|造成|不落盘|不写入|不更新|不保存|"
    r"的\s*(?:bug|问题|缺陷|漏洞|故障|异常|错误|逻辑|分支|路径|情况|现象)))"
)
_ZH_AGENT_NOUN_SUFFIX_GUARD_PAT = r"(?!器|仪|员|师)"
_ZH_AGENT_OR_MODE_NOUN_SUFFIX_GUARD_PAT = (
    r"(?!器|仪|员|师|模式|开关|标志|标记|状态|级别|等级|选项|参数)"
)
_ZH_SUBSYS_FAULT_PRED_AHEAD_PAT = (
    r"(?!(?:日志|记录|表|库|线程|进程|守护进程|任务|作业|队列|服务|系统|模块|组件|脚本|引擎|客户端|节点|实例|集群|通道|管道|链路|连接|接口|端点|缓冲(?:区)?|缓存|锁|句柄)[ \t]*"
    r"(?:(?:在[ \t]*[^，,。！？!?\n；;]{0,12}?|未|没|没有|已|已经|被|自动|异常|意外|突然|频繁|持续)[ \t]*)*"
    r"(?:崩溃|挂掉|宕机|超时|失败|报错|出错|异常|故障|中断|断连|断开|卡死|卡住|阻塞|丢失|漏写|丢包|延迟|"
    r"不可用|停止|停用|关闭|禁用|开启|启用|启动|重启|退出|终止|拒绝|失效|过期|"
    r"未落盘|不落盘|不写入|不保存|未开启|未启用|未启动|满|为空))"
)
_ZH_ALL_AGENTIVE_INSPECT_VERB_PAT = (
    r"(?:排查|调查|检查|查看|查询|审查|审阅|评审|复核|核验|查验|检阅|走查|分析|核查|核对|评估|调研|定位|阅读|查阅|读取|浏览|复盘|观察|排障|溯源|摸排|检视|审视|研判|探查|探究|剖析|审计|调试|诊断|巡检|监控)"
    rf"{_ZH_AGENT_NOUN_SUFFIX_GUARD_PAT}"
)
_ZH_SUBJECTLESS_INSPECT_VERB_PAT = (
    r"(?:(?:排查|调查|查看|审查|审阅|评审|复核|核验|查验|检阅|走查|核对|调研|阅读|查阅|浏览|复盘|排障|溯源|摸排|检视|审视|研判|探查|探究|剖析)"
    rf"{_ZH_AGENT_NOUN_SUFFIX_GUARD_PAT}"
    r"|(?:查询|检查|分析|核查|评估|定位|读取|观察)"
    rf"{_ZH_AGENT_NOUN_SUFFIX_GUARD_PAT}{_ZH_SUBSYS_FAULT_PRED_AHEAD_PAT}"
    r"|(?:审计|调试|诊断|巡检|监控)"
    rf"{_ZH_AGENT_OR_MODE_NOUN_SUFFIX_GUARD_PAT}{_ZH_SUBSYS_FAULT_PRED_AHEAD_PAT})"
)
_ZH_INSPECT_ACTION_VERB_PAT = _ZH_SUBJECTLESS_INSPECT_VERB_PAT
_ZH_DANG_ACTOR_PAT = r"(?:你|您|我|我们|咱们|大家|用户|开发者|工程师|代理|助手|模型|agent|assistant|model)"
_ZH_DANG_MANNER_ADV_PAT = (
    r"(?:在|正在|只|仅|先|去|来|非常|十分|极其|格外|特别|相当|很|更|最|尽量|尽可能|"
    r"仔细|认真|深入|全面|详细|逐一|逐行|逐步|逐个|逐条|逐项|一一|挨个|反复|快速|简单|初步|重新|继续|进一步|完整|彻底|系统)(?:地)?"
)
_ZH_SAFE_INSPECT_TIME_PREFIX_PAT = (
    rf"(?:(?:在|当(?!(?:前|初|时|下|场|即|日|天|年)))[ \t]*)?"
    rf"(?:"
    rf"{_ZH_DANG_ACTOR_PAT}[ \t]*(?:{_ZH_DANG_MANNER_ADV_PAT}[ \t]*)*+(?:{_ZH_ALL_AGENTIVE_INSPECT_VERB_PAT}|(?:进行|开展|执行|做)[ \t]*[^，,。！？!?\n；;禁不切严勿别]{{0,14}}?{_ZH_ALL_AGENTIVE_INSPECT_VERB_PAT})"
    rf"|(?:{_ZH_DANG_MANNER_ADV_PAT}[ \t]*)++(?:{_ZH_ALL_AGENTIVE_INSPECT_VERB_PAT}|(?:进行|开展|执行|做)[ \t]*[^，,。！？!?\n；;禁不切严勿别]{{0,14}}?{_ZH_ALL_AGENTIVE_INSPECT_VERB_PAT})"
    rf"|{_ZH_SUBJECTLESS_INSPECT_VERB_PAT}"
    rf")"
    rf"[^，,。！？!?\n；;禁不切严勿别]{{0,24}}?(?:时|的时候|期间|过程中|阶段|中|内|里)[ \t]*"
)
_ZH_ANY_MANNER_ADV_PAT = (
    r"(?:(?:以|用|采取|通过)\s*(?:任何|一切)\s*(?:方式|形式|手段|途径)\s*|(?:任何|一切)\s*(?:形式|方式|种类|类型|性质)(?:的|上)?\s*)"
)
_ZH_BLANKET_SESSION_NOUN_PAT = (
    r"(?:任务|会话|运行|执行|过程|流程|排查|诊断|审计|审查|评审|分析|检查|巡检|评估|核查)"
)
_ZH_BLANKET_LOC_SUFFIX_PAT = r"(?:中|内|里|期间|过程中|阶段)"
_ZH_BLANKET_CLAUSE_BODY_PREFIX_PAT = (
    r"(?:(?:请(?:注意)?(?!问|教)|注意|务必|千万|一定|严格|全程|一律|始终|绝对|切记|暂时|先)[ \t]*"
    r"|(?:在[ \t]*)?(?:未|没|没有)(?:经|获|获得|得到|取得|拿到|收到)?[^，,。！？!?\n；;请勿禁不切严]{0,14}?(?:批准|授权|许可|同意|确认|指示|指令|批示)(?:前|之前|以前|时)?[ \t]*"
    rf"|(?:在[ \t]*)?(?:本次|这次|此次|本轮|当前|目前|整个)(?:[ \t]*{_ZH_BLANKET_SESSION_NOUN_PAT})?(?:[ \t]*{_ZH_BLANKET_LOC_SUFFIX_PAT})?(?![ \t]*(?:{_ZH_BLANKET_SESSION_NOUN_PAT}|{_ZH_BLANKET_LOC_SUFFIX_PAT}))[ \t]*"
    rf"|(?:在[ \t]*)?(?:排查|诊断|审计|审查|评审|分析|检查|巡检|评估|核查)[ \t]*{_ZH_BLANKET_LOC_SUFFIX_PAT}[ \t]*"
    rf"|{_ZH_SAFE_INSPECT_TIME_PREFIX_PAT}){{0,3}}"
)
_ZH_BLANKET_CLAUSE_PREFIX_PAT = (
    r"(?:^|(?<![，,。！？!?\n；;：:——（(\[])[，,。！？!?\n；;：:——（(\[]+|(?<!\s)--|--(?![a-zA-Z0-9_])|\s+--?\s+)[ \t]*(?=[\u4e00-\u9fff【\[])"
    r"(?:(?:但是|但|不过|然而|只是|并且|而且|同时|且)[ \t]*)?"
    rf"{_ZH_BLANKET_CLAUSE_BODY_PREFIX_PAT}"
)
_ZH_BARE_BU_PROHIB_HEAD_PAT = (
    r"(?=不)(?<!如果)(?<!若)(?<!当)(?<!假如)(?<!要是)(?<!一旦)"
    r"不(?!要|得|许|准|可|能|必|用|仅|只|光|但|过|是|如|妨|免|难|断|停|会|曾)"
)
_ZH_BARE_BU_NOT_SYMPTOM_TAIL_PAT = (
    r"(?![^，,。！？!?\n；;]{0,24}?(?:而不|却|反而|"
    r"的\s*(?:bug|问题|缺陷|漏洞|故障|异常|错误|逻辑|分支|路径|情况|现象))"
    r"|\s*[，,]?\s*(?:导致|引起|造成))"
)
_ZH_REVIEW_ONLY_CLAUSE_PREFIX_PAT = _ZH_BLANKET_CLAUSE_PREFIX_PAT
_ZH_ADVISORY_OUTPUT_OBJ_PAT = (
    rf"(?:{_ZH_RECOMMEND_NOUN_PAT}|{_ZH_REVIEW_QUAL_PAT}{_ZH_REVIEW_NOUN_PAT}(?:结果|结论|报告|摘要|清单|列表|信息)?|"
    r"(?:问题|风险|差异|根因|原因)(?:清单|列表|分析|说明|总结|汇总)?)"
)
_ZH_BLANKET_PREP_SCOPE_PAT = (
    rf"(?:(?:在|向|往|对|针对)\s*(?:{_ZH_BLANKET_ARTIFACT_OBJ_PAT}(?:\s*(?:和|与|及|或|以及)\s*{_ZH_BLANKET_ARTIFACT_OR_DIR_OBJ_PAT})*(?:\s*(?:中|内|里|上))?"
    rf"|(?:本次|这次|此次|本轮|当前|目前|整个)\s*{_ZH_BLANKET_SESSION_NOUN_PAT}(?:\s*{_ZH_BLANKET_LOC_SUFFIX_PAT})?)\s*)"
)
_ZH_BLANKET_POST_CONTRAST_EXCL_PAT = (
    rf"(?![\s，,；;]*(?:(?:只(?:需(?:要)?|要)?|仅(?:需(?:要)?|要)?)(?!需|要|(?:查|看|读|输出|汇报|报告|返回|打印|展示|显示|说明|解释|介绍|阐述|描述|讲|总结|汇总|分析|统计|对比|比较|检查|审查|审阅|评审|检阅|巡检|盘点|摸排|调研|排查|调查|考察|探究|探查|摸底|排障|溯源|剖析|诊断|审计|核查|核对|检视|审视|研判|评估|观察|追踪|梳理|复盘|了解|阅读|读取|查阅|浏览|研读|通读|翻阅|调阅|细读|精读|预览|检索|搜索|查找|获取|只读|回复|回答|解答|答复|反馈|告知|告诉|列出|列举|找出|查出|查明|搞清楚|弄清楚|定位|确认|核实|保持|维持|(?:用文字|以文字|口头)|(?:做|作|进行|开展)(?:[^，,。！？!?\n；;]{{0,10}}?)?(?:检查|审查|审阅|评审|巡检|排查|分析|查询|查看|审计|核查|诊断|统计|评估|调研|汇报|输出|只读)|(?:提供|给出|提出|给|提|返回|输出|写|做)(?:[^，,。！？!?\n；;]{{0,10}}?)?(?:建议|意见|方案|结论|报告|思路|分析|摘要|总结|说明|清单|列表|原因|根因|结果))(?![^。！？!?\n；;]{{0,40}}?(?:并(?:且)?|同时|然后|再(?:去)?|接着|随后)\s*{_ZH_COORD_FIX_ADV_PREFIX_PAT}(?:修复|修改|改动|更改|更动|变更|更新|实现|写入|写回|保存|存入|删除|移除|新增|添加|补充|创建|重构|覆盖|重写|(?:把|将)\S)))|而是|而只|而仅"
    r"|而(?=\s*(?:修复|修改|改动|更新|新增|添加|补充|创建|写入|删除))"
    r"|改为|改成|转而|换成|替代"
    r"|先(?=\s*(?:新增|添加|补充|创建|编写|写|补|修复|修改|更新))"
    r"|另外(?=\s*(?:新增|添加|补充|创建|编写|写))"
    r"|但|但是|不过|通过))"
)
_EN_NOT_READONLY_FEATURE_MOD_NOUN_PAT = (
    rf"(?!\s+(?:(?!(?:and|or|but|so|yet|for|nor|to|in|on|at|by|with|from|of|during|across|over|within|under|through|into|without|about|against|via|per|throughout|inside|outside|around|between|as|until|unless|before|after|while|when|if|{_READ_VERBS_PAT}|{_EN_BLANKET_SESSION_ACTIVITY_NOUN_PAT}|audits?|checks?|reviews?|inspections?|scans?|passes|runs?)\b){_EN_HYPHEN_WORD_PAT}\s+){{0,2}}{_EN_READONLY_FEATURE_NOUN_PAT}\b)"
)
_EN_NEG_INVERSION_PREP_PAT = (
    r"(?:under[\s-]+no[\s-]+(?:circumstances?|conditions?)|in[\s-]+no[\s-]+(?:case|event|way|manner)|"
    r"at[\s-]+no[\s-]+(?:time|point|stage)|by[\s-]+no[\s-]+means|on[\s-]+no[\s-]+account)"
)
_UNCONDITIONAL_READONLY_OVERRIDE_RE = _LazyRegex(
    rf"(?<![a-z0-9_])(?:read[\s-]?only|readonly)(?![a-z0-9_]){_EN_NOT_READONLY_FEATURE_MOD_NOUN_PAT}{_STRICT_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}"
    rf"|(?<![a-z0-9_]){_READ_VERBS_PAT}-only(?![a-z0-9_]){_EN_NOT_READONLY_FEATURE_MOD_NOUN_PAT}{_EN_NOT_FOLLOWED_BY_COORD_FIX_PAT}"
    rf"|{_EN_CLAUSE_START_ANCHOR_PAT}(?:(?:mode|scope|policy|stance)[\s-]+(?:is[\s-]+)?)?{_READ_VERBS_PAT}\s+only(?:[\s-]+{_EN_READ_BLANKET_TARGET_PAT})?{_EN_BLANKET_PROHIB_TAIL_PAT}{_EN_BLANKET_CLAUSE_END_LOOKAHEAD}{_EN_NOT_FOLLOWED_BY_COORD_FIX_PAT}"
    rf"|{_EN_CLAUSE_START_ANCHOR_PAT}(?:(?:you|we)[\s-]+(?:(?:should|must|may|can|will)[\s-]+)?|(?:do|perform|conduct|run)[\s-]+)?only[\s-]+{_READ_VERBS_PAT}(?![a-z0-9_])(?:[\s-]+{_EN_READ_BLANKET_TARGET_PAT})?{_EN_BLANKET_PROHIB_TAIL_PAT}{_EN_BLANKET_CLAUSE_END_LOOKAHEAD}{_EN_NOT_FOLLOWED_BY_COORD_FIX_PAT}"
    rf"|{_EN_CLAUSE_START_ANCHOR_PAT}(?:{_EN_REVIEW_LIGHT_VERB_PREFIX_PAT}(?:(?:a|an|one|the|your|our|some)[\s-]+)?{_EN_REVIEW_ONLY_NOUN_PAT}[\s-]+only|only[\s-]+{_EN_REVIEW_LIGHT_VERB_PREFIX_PAT}(?:(?:a|an|one|the|your|our|some)[\s-]+)?{_EN_REVIEW_ONLY_NOUN_PAT}|only[\s-]+(?:suggest|propose|recommend|advise|describe|outline)(?:[\s-]+{_EN_ADVISORY_OBJ_PAT})?|(?:{_READ_VERBS_PAT}[\s-]+{_EN_READ_BLANKET_TARGET_PAT}|(?:suggest|propose|recommend)[\s-]+{_EN_ADVISORY_OBJ_PAT})[\s-]+only){_EN_BLANKET_PROHIB_TAIL_PAT}{_EN_BLANKET_CLAUSE_END_LOOKAHEAD}{_EN_NOT_FOLLOWED_BY_COORD_FIX_PAT}"
    rf"|{_EN_CLAUSE_START_ANCHOR_PAT}(?:(?:\[\s*(?:read[\s-]?only|readonly)\s+mode\s*\]|\(\s*(?:read[\s-]?only|readonly)\s+mode\s*\))|(?:(?:switch|enter|go|move|transition)\s+(?:to|into)\s+|(?:enter|enable|activate|enforce|keep|maintain|use)\s+|(?:stay|remain|keep|operate|run|execute|work)\s+(?:(?:strictly|exclusively|only)\s+)?(?:in|under|within)\s+|(?:strictly|exclusively|only|always)\s+(?:(?:in|under|using|use)\s+)?)(?:read[\s-]?only|readonly)\s+mode){_EN_BLANKET_PROHIB_TAIL_PAT}{_EN_BLANKET_CLAUSE_END_LOOKAHEAD}{_EN_NOT_FOLLOWED_BY_COORD_FIX_PAT}"
    rf"|(?<![a-z0-9_])(?:(?:make|perform|apply|introduce|produce)[ \t-]+)?(?:no|zero)[\s-]+(?:{_L0_DET_OR_MOD_UNIT_PAT}[ \t-]+)*{_CORE_CHANGE_NOUNS_PAT}(?:[ \t-]+(?:to|in|into|on|across|within|inside|throughout)[ \t-]+{_EN_BLANKET_PROHIB_COORD_CORE_PAT})?(?:[ \t-]+(?:(?:should|must|may|shall|ought[ \t-]+to|is[ \t-]+to|are[ \t-]+to|can|will)[ \t-]+(?:ever[ \t-]+)?be[ \t-]+(?:{_CORE_PASSIVE_MUT_PARTICIPLES_PAT}|allowed|permitted|authorized|authorised)|(?:(?:is|are)[ \t-]+)?(?:ever[ \t-]+)?(?:allowed|permitted|authorized|authorised|acceptable)(?:[ \t-]+to[ \t-]+be[ \t-]+{_CORE_PASSIVE_MUT_PARTICIPLES_PAT})?))?{_EN_BLANKET_PROHIB_TAIL_PAT}{_EN_BLANKET_CLAUSE_END_LOOKAHEAD}{_STRICT_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}(?!{_EN_SCOPE_EXCL_AFTER_PAT})"
    rf"|(?:^|(?<![.!?;:。！？\n；：])[.!?;:。！？\n；：]+|,\s*(?:(?:and|but|however|yet)\s+)?|(?<!\s)--|--(?![a-zA-Z0-9_])|\s+--?\s+)[ \t]*(?:(?:please|kindly|strictly)\s+)*(?:nothing|none[ \t-]+of[ \t-]+{_L0_PASSIVE_COORD_TARGET_PAT}|(?:no|zero|neither|not[ \t-]+(?:even[ \t-]+)?(?:a|an|one|any)(?:[ \t-]+single)?)[ \t-]+{_L0_PASSIVE_COORD_TARGET_PAT})[\s-]+(?:(?:should|must|may|shall|ought[ \t-]+to|is[ \t-]+to|are[ \t-]+to)[ \t-]+(?:ever[ \t-]+)?be[ \t-]+(?:{_CORE_PASSIVE_MUT_PARTICIPLES_PAT}|allowed|permitted|authorized|authorised)|(?:is|are)[ \t-]+(?:ever[ \t-]+)?(?:allowed|permitted|authorized|authorised)(?:[ \t-]+to[ \t-]+be[ \t-]+{_CORE_PASSIVE_MUT_PARTICIPLES_PAT})?){_EN_BLANKET_PROHIB_TAIL_PAT}{_EN_BLANKET_CLAUSE_END_LOOKAHEAD}{_STRICT_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}(?!{_EN_SCOPE_EXCL_AFTER_PAT})"
    rf"|(?:^|(?<![.!?;:。！？\n；：])[.!?;:。！？\n；：]+|,\s*(?:but|however|yet)\s+|(?<!\s)--|--(?![a-zA-Z0-9_])|\s+--?\s+)[ \t]*(?:(?:please|kindly|strictly)\s+)*(?:(?:even[ \t-]+(?:a|an|one)(?:[ \t-]+single)?[ \t-]+)?{_L0_PASSIVE_COORD_TARGET_PAT}[ \t-]+(?:(?:should[\s-]+not|shouldn't|must[\s-]+not|mustn't|may[\s-]+not|shall[\s-]+not|is[\s-]+not[ \t-]+to|are[\s-]+not[ \t-]+to|ought[\s-]+not[ \t-]+to)[ \t-]+(?:ever[ \t-]+)?be[ \t-]+{_CORE_PASSIVE_MUT_PARTICIPLES_PAT}|(?:is|are)[ \t-]+(?:(?:strictly|completely|totally|entirely)[ \t-]+)?(?:not[ \t-]+(?:allowed|permitted|authorized|authorised)(?:[ \t-]+to[ \t-]+be[ \t-]+{_CORE_PASSIVE_MUT_PARTICIPLES_PAT})?|forbidden|prohibited|disallowed|off[ \t-]+limits|out[ \t-]+of[ \t-]+(?:scope|bounds))|(?:(?:(?:must|should|shall|may|will|can|ought[ \t-]+to|is[ \t-]+to|are[ \t-]+to|need(?:s)?[ \t-]+to)[ \t-]+(?:(?:always|strictly|completely|entirely)[ \t-]+)?(?:remains?|stays?|be(?:[ \t-]+(?:kept|left))?))|(?:(?:always|strictly)[ \t-]+)?(?:remains?|stays?))[ \t-]+{_UNCHANGED_STATE_COMP_PAT})|{_L0_BLANKET_GERUND_SUBJ_PAT}[ \t-]+(?:is|are)[ \t-]+(?:(?:strictly|completely|totally|entirely)[ \t-]+)?(?:not[ \t-]+(?:allowed|permitted|authorized|authorised)|forbidden|prohibited|disallowed|off[ \t-]+limits|out[ \t-]+of[ \t-]+(?:scope|bounds))){_EN_BLANKET_PROHIB_TAIL_PAT}{_EN_BLANKET_CLAUSE_END_LOOKAHEAD}{_STRICT_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}(?!{_EN_SCOPE_EXCL_AFTER_PAT})"
    rf"|{_EN_CLAUSE_START_ANCHOR_PAT}{_EN_NEG_INVERSION_PREP_PAT}[\s-]+(?:(?:may|must|should|shall|can|could|will|would|do|does)[\s-]+(?:you|we|i|the[\s-]+(?:agent|assistant)|agents?)[\s-]+(?:ever[\s-]+)?(?:{_EN_CORE_BLANKET_MUT_VERB_COORD_PAT}[\s-]+(?:(?:{_EN_BLANKET_WRITE_DIRECT_OBJ_PAT}[ \t-]+)?(?:to|into|onto|in|on)[\s-]+(?:disk(?![\w/\\-]|\.\w){_EN_BLANKET_PROHIB_TAIL_PAT}|{_EN_BLANKET_PROHIB_COORD_OBJ_PAT})|(?:disk(?![\w/\\-]|\.\w){_EN_BLANKET_PROHIB_TAIL_PAT}|{_EN_BLANKET_PROHIB_COORD_OBJ_PAT}))|(?:make|perform|apply|introduce|produce|do|create|save)[\s-]+(?:{_L0_DET_OR_MOD_UNIT_PAT}[ \t-]+)*{_CORE_CHANGE_NOUNS_PAT}(?:[ \t-]+(?:to|in|into|on|across|within|inside|throughout)[ \t-]+{_EN_BLANKET_PROHIB_COORD_CORE_PAT})?{_EN_BLANKET_PROHIB_TAIL_PAT})|(?:may|must|should|shall|can|could|will|would|is|are)[\s-]+{_L0_PASSIVE_COORD_TARGET_PAT}[\s-]+(?:ever[\s-]+)?(?:to[\s-]+)?be[\s-]+(?:{_CORE_PASSIVE_MUT_PARTICIPLES_PAT}|allowed|permitted|authorized|authorised){_EN_BLANKET_PROHIB_TAIL_PAT}){_EN_BLANKET_CLAUSE_END_LOOKAHEAD}{_STRICT_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}(?!{_EN_SCOPE_EXCL_AFTER_PAT})"
    rf"|(?<![a-z0-9_])(?:do[\s-]+not|don't|must[\s-]+not|mustn't|should[\s-]+not|shouldn't|will[\s-]+not|won't|never|cannot|can't|please[\s-]+do[\s-]+not|please[\s-]+don't)[\s-]+(?:{_EN_CORE_BLANKET_MUT_VERB_COORD_PAT}[\s-]+(?:(?:{_EN_BLANKET_WRITE_DIRECT_OBJ_PAT}[ \t-]+)?(?:to|into|onto|in|on)[\s-]+(?:disk(?![\w/\\-]|\.\w){_EN_BLANKET_PROHIB_TAIL_PAT}|{_EN_BLANKET_PROHIB_COORD_OBJ_PAT})|(?:disk(?![\w/\\-]|\.\w){_EN_BLANKET_PROHIB_TAIL_PAT}|{_EN_BLANKET_PROHIB_COORD_OBJ_PAT})){_EN_BLANKET_CLAUSE_END_LOOKAHEAD}(?!{_EN_SCOPE_EXCL_AFTER_PAT})|(?:make|perform|apply|introduce|produce|do|create|save)[\s-]+(?:{_L0_DET_OR_MOD_UNIT_PAT}[ \t-]+)*{_CORE_CHANGE_NOUNS_PAT}(?:[ \t-]+(?:to|in|into|on|across|within|inside|throughout)[ \t-]+{_EN_BLANKET_PROHIB_COORD_CORE_PAT})?{_EN_BLANKET_PROHIB_TAIL_PAT}{_EN_BLANKET_CLAUSE_END_LOOKAHEAD}(?!{_EN_SCOPE_EXCL_AFTER_PAT}))"
    rf"|(?<![a-z0-9_])(?:leave|keep)[\s-]+{_EN_BLANKET_PROHIB_COORD_CORE_PAT}[\s-]+{_UNCHANGED_STATE_COMP_PAT}{_EN_BLANKET_PROHIB_TAIL_PAT}{_EN_BLANKET_CLAUSE_END_LOOKAHEAD}{_STRICT_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}(?!{_EN_SCOPE_EXCL_AFTER_PAT})"
    rf"|(?<![a-z0-9_])refrain[\s-]+from[\s-]+(?:{_EN_CORE_BLANKET_MUT_GERUND_COORD_PAT}[\s-]+(?:(?:{_EN_BLANKET_WRITE_DIRECT_OBJ_PAT}[ \t-]+)?(?:to|into|onto|in|on)[\s-]+(?:disk(?![\w/\\-]|\.\w){_EN_BLANKET_PROHIB_TAIL_PAT}|{_EN_BLANKET_PROHIB_COORD_OBJ_PAT})|(?:disk(?![\w/\\-]|\.\w){_EN_BLANKET_PROHIB_TAIL_PAT}|{_EN_BLANKET_PROHIB_COORD_OBJ_PAT}))|(?:making|performing|applying|introducing|producing|doing|creating|saving)[\s-]+(?:{_L0_DET_OR_MOD_UNIT_PAT}[ \t-]+)*{_CORE_CHANGE_NOUNS_PAT}(?:[ \t-]+(?:to|in|into|on|across|within|inside|throughout)[ \t-]+{_EN_BLANKET_PROHIB_COORD_CORE_PAT})?{_EN_BLANKET_PROHIB_TAIL_PAT}){_EN_BLANKET_CLAUSE_END_LOOKAHEAD}(?!{_EN_SCOPE_EXCL_AFTER_PAT})"
    rf"|只读(?!模式|视图|副本|权限|状态|连接|字段|属性|事务|节点|库|表|列|缓存|锁|挂载|文件|目录|配置|接口|路由|开关|标记|标志|用户|角色|令牌){_STRICT_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}"
    rf"|(?:只读不写|只看不改|仅看不改){_STRICT_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}"
    rf"|(?<!如果)(?<!若)(?<!当)(?<!假如)(?<!要是)(?<!一旦)(?:(?:不|未)(?:做|作|(?:做|作)出|进行|产生|执行|有任何)\s*(?:任何|一切|丝毫)\s*(?:(?:形式|方式|种类|类型|性质)(?:的|上)?\s*)?(?:{_ZH_PROHIBITED_OBJ_NOUN_PAT}(?:的|上的)?)?(?:修改|改动|变更|更改|更动|写入|写回|保存|存入|更新|编辑|刷盘|落盘|持久化|变动)(?!\s*{_ZH_PROHIBITED_SCOPE_EXCL_PAT})|不改代码|不动代码|不更改代码|不改文件|不动文件|不更改文件|不存文件|不写文件|零修改|零改动|无修改|无改动){_STRICT_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}"
    rf"|(?:{_ZH_REVIEW_ONLY_CLAUSE_PREFIX_PAT}(?:"
    rf"(?:仅查|只查|仅查看|只查看|仅查询|只查询|只检查|仅检查|仅审查|只审查|仅排查|只排查|仅分析|只分析|仅统计|只统计|仅汇报|只汇报|仅做只读)(?:\s*(?:{_ZH_BLANKET_ARTIFACT_OBJ_PAT}|问题(?:根因)?|根因|原因|代码|仓库|项目))?(?=\s*(?:$|[，,。！？!?\n；;）)\]]))"
    rf"|(?:只做|仅做|只作|仅作|只进行|仅进行|只开展|仅开展|仅限(?:于)?|只限(?:于)?|限于)(?:一次|一轮|一个|一份)?\s*{_ZH_REVIEW_QUAL_PAT}(?:{_ZH_REVIEW_NOUN_PAT}|只读)"
    rf"|(?:(?:只|仅)(?:提供|给出|输出|汇报|报告|提出|提|给|返回)(?:一份|一些)?\s*{_ZH_ADVISORY_OUTPUT_OBJ_PAT}|(?:只|仅)(?:输出|汇报|报告)(?=\s*(?:$|[，,。！？!?\n；;）)\]])))"
    rf"){_ZH_NOT_FOLLOWED_BY_COORD_FIX_PAT}{_ZH_NOT_SYMPTOM_CLAUSE_TAIL_PAT})"
    rf"|(?:{_ZH_BLANKET_CLAUSE_PREFIX_PAT}(?:"
    rf"(?:禁止|不要|不得|不许|不准|不允许|不准许|不容许|切勿|请勿|请不要|不可|严禁|勿|别)\s*{_ZH_BLANKET_PREP_SCOPE_PAT}?{_ZH_ANY_MANNER_ADV_PAT}?(?:(?:进行|(?:做|作)(?:出)?|加以|予以|执行|产生)\s*)?(?:{_ZH_CORE_EDIT_COORD_ACTION_PAT}\s*)?(?:(?:任何|所有|全部|一切)(?:(?:形式|方式|种类|类型|性质)(?:的|上)?)?\s*)?(?!\s*(?:{_ZH_PROHIBITED_SCOPE_EXCL_PAT}|测试|单测|用例|现有|原有|原))(?:(?:(?!{_ZH_PROHIBITED_SCOPE_EXCL_PAT}|测试|单测|用例){_ZH_PROHIBITED_OBJ_NOUN_PAT}(?:的|上的)?\s*)?(?:修改|改动|变更|更改|更动|变动)|{_ZH_BLANKET_ARTIFACT_HEAD_PAT})(?=\s*(?:$|[，,。！？!?\n；;—–\-）)\]])){_ZH_BLANKET_POST_CONTRAST_EXCL_PAT}{_ANY_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}"
    rf"|(?:禁止|不要|不得|不许|不准|不允许|不准许|不容许|切勿|请勿|请不要|不可|不能|严禁|勿|别)\s*{_ZH_ANY_MANNER_ADV_PAT}?(?:去)?\s*{_ZH_CORE_EDIT_COORD_ACTION_PAT}\s*{_ZH_BLANKET_ARTIFACT_OBJ_PAT}(?:\s*(?:和|与|及|或|以及)\s*{_ZH_BLANKET_ARTIFACT_OR_DIR_OBJ_PAT})*(?=\s*(?:$|[，,。！？!?\n；;—–\-）)\]])){_ZH_BLANKET_POST_CONTRAST_EXCL_PAT}{_ANY_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}"
    rf"|(?:禁止|不要|不得|不许|不准|不允许|不准许|不容许|切勿|请勿|请不要|不可|不能|严禁|勿|别)\s*{_ZH_ANY_MANNER_ADV_PAT}?(?:(?:对|针对|向|往|在|把|将)\s*{_ZH_BLANKET_ARTIFACT_OBJ_PAT}(?:\s*(?:和|与|及|或|以及)\s*{_ZH_BLANKET_ARTIFACT_OR_DIR_OBJ_PAT})*\s*(?:中|内|里|上)?\s*{_ZH_ANY_MANNER_ADV_PAT}?(?:进行|(?:做|作)(?:出)?|加以|予以|执行|产生)?\s*(?:任何|一切|丝毫)?\s*(?:(?:形式|方式|种类|类型|性质)(?:的|上)?\s*)?{_ZH_CORE_EDIT_COORD_ACTION_PAT}(?:\s*(?:任何|一切)?\s*(?:内容|数据|文件|代码|修改|改动|变更|更改|更动|变动))?)(?=\s*(?:$|[，,。！？!?\n；;—–\-）)\]])){_ZH_BLANKET_POST_CONTRAST_EXCL_PAT}{_ANY_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}"
    rf"|{_ZH_BARE_BU_PROHIB_HEAD_PAT}\s*(?:"
    rf"{_ZH_BLANKET_PREP_SCOPE_PAT}?{_ZH_ANY_MANNER_ADV_PAT}?(?:(?:进行|(?:做|作)(?:出)?|加以|予以|执行|产生)\s*)?(?:{_ZH_CORE_EDIT_COORD_ACTION_PAT}\s*)?(?:任何|所有|全部|一切)(?:(?:形式|方式|种类|类型|性质)(?:的|上)?)?\s*(?!\s*(?:{_ZH_PROHIBITED_SCOPE_EXCL_PAT}|测试|单测|用例|现有|原有|原))(?:{_ZH_BLANKET_ARTIFACT_HEAD_PAT}|修改|改动|变更|更改|更动|变动)"
    rf"|{_ZH_ANY_MANNER_ADV_PAT}?(?:去)?\s*{_ZH_CORE_EDIT_COORD_ACTION_PAT}\s*{_ZH_BLANKET_ARTIFACT_OBJ_PAT}(?:\s*(?:和|与|及|或|以及)\s*{_ZH_BLANKET_ARTIFACT_OR_DIR_OBJ_PAT})*"
    rf"|{_ZH_ANY_MANNER_ADV_PAT}?(?:对|针对|向|往|在|把|将)\s*{_ZH_BLANKET_ARTIFACT_OBJ_PAT}(?:\s*(?:和|与|及|或|以及)\s*{_ZH_BLANKET_ARTIFACT_OR_DIR_OBJ_PAT})*\s*(?:中|内|里|上)?\s*(?:进行|(?:做|作)(?:出)?|加以|予以|执行|产生)?\s*(?:任何|一切|丝毫)?\s*{_ZH_CORE_EDIT_COORD_ACTION_PAT}(?:\s*(?:任何|一切)?\s*(?:内容|数据|文件|代码|修改|改动|变更|更改|更动|变动))?"
    rf")(?=\s*(?:$|[，,。！？!?\n；;—–\-）)\]])){_ZH_BLANKET_POST_CONTRAST_EXCL_PAT}{_ZH_BARE_BU_NOT_SYMPTOM_TAIL_PAT}{_ANY_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}"
    rf"|(?:(?:任何|所有|全部|一切|整个|全仓)(?:的)?\s*(?!{_ZH_PROHIBITED_SCOPE_EXCL_PAT}|测试|单测|用例|现有|原有|原){_ZH_BLANKET_ARTIFACT_HEAD_PAT}(?:\s*(?:和|与|及|或|以及)\s*{_ZH_BLANKET_ARTIFACT_OR_DIR_OBJ_PAT})*\s*(?:均|都|一律|统统|全|全部|全程|一概|绝)?\s*(?:不允许|不准许|不容许|不准|不许|不得|不可|不能|禁止|严禁|不要|切勿|请勿|请不要|无需|无须|不必|不用|别)\s*{_ZH_ANY_MANNER_ADV_PAT}?(?:(?:被|去|再|进行|(?:做|作)(?:出)?|加以|予以)\s*)*(?:任何|一切|丝毫)?\s*{_ZH_CORE_EDIT_COORD_ACTION_PAT}|(?:任何|一切|所有)\s*(?:(?:形式|方式|种类|类型|性质|层面|方面)(?:的|上的)?\s*)?(?:(?!{_ZH_PROHIBITED_SCOPE_EXCL_PAT}|测试|单测|用例){_ZH_PROHIBITED_OBJ_NOUN_PAT}(?:的|上的)?\s*)?(?:(?:形式|方式|种类|类型|性质)(?:的|上的)?\s*)?(?:修改|改动|变更|更改|更动|变动|写入|写回|保存|编辑|覆盖|重写)\s*(?:均|都|一律|统统|一概|绝)?\s*(?:不允许|不准许|不容许|不准|不许|不得|不可|不能|禁止|严禁))(?=\s*(?:$|[，,。！？!?\n；;—–\-）)\]])){_ZH_BLANKET_POST_CONTRAST_EXCL_PAT}{_ANY_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}"
    rf"|(?:(?:(?:所有|全部|一切|整个|全仓|当前|本地|现有)(?:的)?\s*{_ZH_BLANKET_ARTIFACT_HEAD_PAT}|(?:代码库|文件系统|仓库|工作树|工作区|项目代码|仓库代码|本地代码))\s*(?:请|务必|严格|全程|均|都|一律|全部|统统)?\s*(?:保持不变|维持不变|原封不动|保持原样|维持现状|保留原样)|(?:保持|维持|保留)\s*(?:(?:所有|全部|一切|整个|全仓|当前|本地|现有)(?:的)?\s*{_ZH_BLANKET_ARTIFACT_HEAD_PAT}|(?:代码库|文件系统|仓库|工作树|工作区|项目代码|仓库代码|本地代码))\s*(?:不变|原样|原状|原封不动|现状|不动))(?=\s*(?:$|[，,。！？!?\n；;—–\-）)\]])){_ZH_BLANKET_POST_CONTRAST_EXCL_PAT}{_STRICT_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}"
    rf"|(?:(?:\[\s*只读模式\s*\]|【\s*只读模式\s*】)|(?:进入|切换(?:为|到|成)|开启|启用|保持|维持|全程(?:使用|采用|保持)?)\s*只读模式(?:(?:下|中)?(?:\s*(?:运行|执行|工作|操作))?)?(?:[\s，,]*(?:并(?:且)?|同时|然后)\s*(?:只(?:需(?:要)?|要)?|仅(?:需(?:要)?|要)?)?(?:分析|排查|检查|查看|查询|审查|审阅|评审|巡检|列出|列举|说明|解释|介绍|总结|汇总|汇报|报告|输出|返回|打印|展示|告诉|告知|定位|找出|查出|查明|统计|诊断|审计|核查|评估|观察|梳理|复盘)(?:(?!(?:[，,。！？!?\n；;：:—–]|(?:\s+--?\s+|(?<!\s)--|--(?![a-zA-Z0-9_]))|{_STRICT_AFTER_CLAUSE_MUT_SEQ_PAT})).){{0,48}})?)(?=\s*(?:$|[，,。！？!?\n；;—–\-）)\]])){_ZH_BLANKET_POST_CONTRAST_EXCL_PAT}{_ZH_NOT_FOLLOWED_BY_COORD_FIX_PAT}{_ZH_NOT_SYMPTOM_CLAUSE_TAIL_PAT}"
    rf"))",
    re.IGNORECASE | re.MULTILINE,
)
_OVERRIDE_SENT_BREAK_RE = re.compile(
    r"(?:[!?;。！？\n；：]|:(?!\d|[/\\])|(?<!\be\.g)(?<!\bi\.e)(?<!\betc)(?<!\bvs)(?<!\bcf)\.(?![\w/\\]|\./))",
    re.IGNORECASE,
)
_OVERRIDE_ADVERSATIVE_RESET_RE = re.compile(
    r"(?:[,，]\s*(?:but|however|yet)\b|[，,]\s*(?:但是|但|不过|然而|只是))",
    re.IGNORECASE,
)
_OVERRIDE_DASH_SEP_RE = re.compile(
    r"(?:\s+--?\s+|(?<!\s)--|--(?![a-zA-Z0-9_]))",
)
_OVERRIDE_NEG_ENUM_TAIL_SKIP_RE = _LazyRegex(
    rf"^\s*[,，]\s*(?:{_EN_NEG_ENUM_OR_TAIL_EXEMPT_PAT}|{_ZH_NEG_ENUM_OR_TAIL_EXEMPT_PAT})",
    re.IGNORECASE,
)
_STANDALONE_READONLY_MODE_TOKEN_RE = re.compile(
    r"^(?:(?:please|strictly|always|全程|严格|务必|一律)\s*)*(?:read[\s-]?only|readonly|只读|只读不写|只看不改|仅看不改|零修改|零改动|无修改|无改动)$",
    re.IGNORECASE,
)
_ZH_DANG_INSPECT_GUARD_PAT = (
    rf"(?![ \t]*(?:{_ZH_DANG_ACTOR_PAT}[ \t]*(?:{_ZH_DANG_MANNER_ADV_PAT}[ \t]*)*+(?:{_ZH_ALL_AGENTIVE_INSPECT_VERB_PAT}|(?:进行|开展|执行|做)[ \t]*[^，,。！？!?\n；;]{{0,14}}?{_ZH_ALL_AGENTIVE_INSPECT_VERB_PAT})"
    rf"|(?:{_ZH_DANG_MANNER_ADV_PAT}[ \t]*)++(?:{_ZH_ALL_AGENTIVE_INSPECT_VERB_PAT}|(?:进行|开展|执行|做)[ \t]*[^，,。！？!?\n；;]{{0,14}}?{_ZH_ALL_AGENTIVE_INSPECT_VERB_PAT})"
    rf"|(?:进行|开展|执行|做)[ \t]*[^，,。！？!?\n；;]{{0,14}}?{_ZH_ALL_AGENTIVE_INSPECT_VERB_PAT}"
    rf"|{_ZH_SUBJECTLESS_INSPECT_VERB_PAT}))"
)
# Mutually exclusive non-`-ly` modifiers + `[a-z]{3,16}ly` under possessive `*+` prevents O(2^N) backtracking!
_EN_INSPECT_ADV_CHAIN_PAT = (
    r"(?:(?:only|just|first|still|very|more|most|quite|rather|pretty|super|extra|so|too|[a-z]{3,16}ly)[ \t]+)*+"
)
_EN_INSPECT_NOUN_TARGET_PAT = (
    r"(?:(?:a|an|the|this|that|our|your|any)[ \t]+)?(?:[a-z][a-z0-9-]*[ \t]+){0,5}"
    r"(?:check|checks|audit|audits|review|reviews|inspection|inspections|analysis|analyses|"
    r"diagnosis|diagnoses|investigation|investigations|triage|walkthrough|scan|scans|look|peek|glance|pass|passes)"
)
_EN_INSPECT_FINITE_OR_PART_VERB_PAT = (
    r"(?:investigat(?:e|es|ing)|debug(?:s|ging)?|diagnos(?:e|es|ing)|inspect(?:s|ing)?|"
    r"review(?:s|ing)?|audit(?:s|ing)?|analy[sz](?:e|es|ing)|check(?:s|ing)?|"
    r"examin(?:e|es|ing)|explor(?:e|es|ing)|triag(?:e|es|ing)|troubleshoot(?:s|ing)?|"
    r"prob(?:e|es|ing)|trac(?:e|es|ing)|walk(?:s|ing)?[ \t]+through|step(?:s|ping)?[ \t]+through|"
    r"look(?:s|ing)?[ \t]+(?:at|into|through|over)|go(?:es|ing)?[ \t]+(?:through|over)|"
    r"read(?:s|ing)?(?:[ \t]+through)?|skim(?:s|ming)?(?:[ \t]+through)?|brows(?:e|es|ing)|"
    r"scan(?:s|ning)?|profil(?:e|es|ing)|reproduc(?:e|es|ing)|verif(?:y|ies|ying)|validat(?:e|es|ing)|"
    rf"(?:run(?:s|ning)?|do(?:es|ing)?|perform(?:s|ing)?|conduct(?:s|ing)?|carry(?:ing)?[ \t]+out|mak(?:e|es|ing)|tak(?:e|es|ing)|hav(?:e|es|ing))[ \t]+{_EN_INSPECT_NOUN_TARGET_PAT})"
)
_EN_GERUND_SUBJ_FAULT_PRED_PAT = (
    r"(?:is|are|was|were|has|have|had|fails?|failed|crashes|crashed|hangs?|hung|"
    r"times?[ \t]+out|timed[ \t]+out|throws?|threw|raises?|raised|stops?|stopped|"
    r"exits?|exited|breaks?|broke|errors?|errored|panics?|panicked|aborts?|aborted)"
)
_EN_INSPECT_PARTICIPLE_ONLY_VERB_PAT = (
    r"(?:(?:investigating|debugging|diagnosing|inspecting|reviewing|auditing|"
    r"analy[sz]ing|checking|examining|exploring|triaging|troubleshooting|"
    r"probing|tracing|walking[ \t]+through|stepping[ \t]+through|"
    r"looking[ \t]+(?:at|into|through|over)|going[ \t]+(?:through|over)|"
    r"reading(?:[ \t]+through)?|skimming(?:[ \t]+through)?|browsing|"
    r"scanning|profiling|reproducing|verifying|validating)"
    rf"(?![ \t]+(?:(?!(?:do|don't|must|mustn't|should|shouldn't|never|please|refrain|leave|keep|make|no|zero|nothing|{_EN_GERUND_SUBJ_FAULT_PRED_PAT})\b)[a-z0-9_./-]+[ \t]+){{0,4}}+{_EN_GERUND_SUBJ_FAULT_PRED_PAT}\b)"
    rf"|(?:running|doing|performing|conducting|carrying[ \t]+out|making|taking|having)[ \t]+{_EN_INSPECT_NOUN_TARGET_PAT})"
)
_EN_WHEN_WHILE_NOT_INSPECT_PAT = (
    rf"(?:when|whenever|while)\b(?![ \t]+(?:"
    rf"(?:you|we|i|the[ \t]+(?:agent|assistant|reviewer|auditor|user)|agents?|reviewers?)"
    rf"(?:[ \t]+(?:are|am|is|were|was)|'re|'m)?[ \t]+{_EN_INSPECT_ADV_CHAIN_PAT}{_EN_INSPECT_FINITE_OR_PART_VERB_PAT}"
    rf"|{_EN_INSPECT_ADV_CHAIN_PAT}{_EN_INSPECT_PARTICIPLE_ONLY_VERB_PAT})\b)"
)
_CONDITIONAL_SENT_ANTECEDENT_RE = re.compile(
    rf"(?:^\s*[,;:]?\s*(?:(?:unless[\s-]+and[\s-]+until|until[\s-]+and[\s-]+unless|if|unless|until|before|after|once|as[\s-]+soon[\s-]+as|in[\s-]+case|provided|assuming)\b|{_EN_WHEN_WHILE_NOT_INSPECT_PAT})"
    rf"|(?:[,;:]\s*(?:(?:and|or|but|then|yet)\s+)?|\b(?:and|or|but)\s+)(?:(?:unless[\s-]+and[\s-]+until|until[\s-]+and[\s-]+unless|if|once|unless|until|before|after|as[\s-]+soon[\s-]+as|in[\s-]+case|provided(?:\s+that)?|assuming(?:\s+that)?)\b|{_EN_WHEN_WHILE_NOT_INSPECT_PAT})"
    r"|(?:如果|若|假如|要是|一旦|除非|只要|只有|(?:未|没|没有)[^。！？!?\n；;]{0,24}?(?:前|之前|以前|时)"
    rf"|当(?!(?:前|初|时|下|场|即|日|天|年)){_ZH_DANG_INSPECT_GUARD_PAT}[^。！？!?\n；;]{{0,28}}?(?:时|后|之后|的时候)))",
    re.IGNORECASE,
)
_ZH_BARE_BU_L0_MATCH_HEAD_RE = re.compile(
    rf"^(?:(?:但是|但|不过|然而|只是|并且|而且|同时|且)[ \t]*)?{_ZH_BLANKET_CLAUSE_BODY_PREFIX_PAT}"
    r"不(?!要|得|许|准|可|能)",
    re.IGNORECASE,
)
_ZH_BARE_BU_NON_TIME_SHI_LOOKBEHIND_PAT = (
    r"(?<!超时)(?<!耗时)(?<!延时)(?<!计时)(?<!临时)(?<!平时)(?<!同时)"
    r"(?<!届时)(?<!随时)(?<!按时)(?<!准时)(?<!即时)(?<!适时)(?<!过时)时"
)
_ZH_BARE_BU_FAULT_CONTEXT_PREFIX_RE = re.compile(
    rf"(?:(?P<colon_lbl>(?:缺陷|故障|问题|现象|现状|表现|原因|行为|报错|异常|症状|bug|issue|symptom)\s*[：:])\s*(?:[^。！？!?\n；;]{{0,28}}?(?:{_ZH_BARE_BU_NON_TIME_SHI_LOOKBEHIND_PAT}|的时候|后|之后|以后|下|情况下|场景下)\s*[，,]\s*)?"
    rf"|(?!(?:本次|这次|此次|本轮|当前|目前|整个)\s*(?:任务|会话|运行|执行|过程|流程|排查|诊断|审计|审查|评审|分析|检查|巡检|评估|核查)(?:中|内|里|期间|过程中|阶段)?\s*[，,]\s*$)[^，,。！？!?\n；;：:]{{1,28}}?(?:{_ZH_BARE_BU_NON_TIME_SHI_LOOKBEHIND_PAT}|的时候|后|之后|以后|情况下|场景下|条件下)\s*[，,])\s*$",
    re.IGNORECASE,
)
_ZH_BARE_BU_IO_SYMPTOM_VERB_RE = re.compile(
    r"(?:写入|写回|写到|写进|写至|保存|存入|存到|存进|存至|刷盘|落盘|持久化|导出|更新|覆盖|不写文件|不存文件)"
)
_ZH_EXPLICIT_DIRECTIVE_FRAME_RE = re.compile(
    r"(?:请(?:注意)?(?!问|教)|注意|务必|千万|一定|严格|全程|一律|始终|绝对|切记|暂时|先|本次|这次|此次|本轮)"
)
_ZH_READ_INSPECT_CUE_RE = re.compile(
    rf"(?:{_ZH_DANG_ACTOR_PAT}[ \t]*(?:{_ZH_DANG_MANNER_ADV_PAT}[ \t]*)*+{_ZH_ALL_AGENTIVE_INSPECT_VERB_PAT}"
    rf"|(?:(?:非常|十分|极其|格外|特别|相当|很|更|最|尽量|尽可能)[ \t]*)*+(?:仔细|认真|深入|全面|详细|逐一|逐行|逐步|逐个|逐条|逐项|一一|挨个|反复)(?:地)?[ \t]*{_ZH_ALL_AGENTIVE_INSPECT_VERB_PAT}"
    r"|(?:排查|调查|查看|审查|审阅|评审|复核|核验|查验|检阅|走查|核对|调研|排障|溯源|摸排|检视|审视|研判|探查|探究|剖析|说明|解释|汇报|总结|梳理)"
    rf"{_ZH_AGENT_NOUN_SUFFIX_GUARD_PAT}"
    r"|(?:查询|检查|分析|核查|评估|定位)"
    rf"{_ZH_AGENT_NOUN_SUFFIX_GUARD_PAT}{_ZH_SUBSYS_FAULT_PRED_AHEAD_PAT}"
    r"|(?:审计|调试|诊断|巡检|监控)"
    rf"{_ZH_AGENT_OR_MODE_NOUN_SUFFIX_GUARD_PAT}{_ZH_SUBSYS_FAULT_PRED_AHEAD_PAT}"
    r"|只读|只看|仅看|只查|仅查|只输出|仅输出|(?:输出|给出|生成|提供)\s*(?:诊断|分析|排查|检查|审查|审计)?\s*报告)"
)
_ZH_FAULT_OR_BUG_CONTEXT_CUE_RE = re.compile(
    r"(?:目前|当前|现在|现阶段|现象|现状|表现|故障|缺陷|异常|报错|崩溃|超时|中断|失败|丢失|漏写|"
    r"\b(?:bugs?|issues?|defects?|regressions?|failures?|errors?|crashes?|timeouts?|symptoms?)\b)",
    re.IGNORECASE,
)
_ZH_TOPIC_PREAMBLE_HEAD_RE = re.compile(r"^\s*(?:关于|针对|对于|有关|围绕)")


def _is_bare_bu_fault_symptom_prefix(chk: str, sent_start: int, body_start: int) -> bool:
    pre_win = chk[max(sent_start, body_start - 72) : body_start]
    if not pre_win:
        return False
    fm = _ZH_BARE_BU_FAULT_CONTEXT_PREFIX_RE.search(pre_win)
    if fm is None:
        return False
    fault_seg = pre_win[fm.start() :]
    if _ZH_READ_INSPECT_CUE_RE.search(fault_seg) or _ZH_EXPLICIT_DIRECTIVE_FRAME_RE.search(fault_seg):
        return False
    if fm.group("colon_lbl") is not None:
        before_colon_clause = re.split(r"[,，;；]", pre_win[: fm.start()])[-1]
        if _ZH_READ_INSPECT_CUE_RE.search(before_colon_clause) or _ZH_EXPLICIT_DIRECTIVE_FRAME_RE.search(
            before_colon_clause
        ):
            return False
    return True
_CONSEQUENT_MUT_IMP_LEAD_RE = re.compile(
    r"^\s*(?:(?:please|then|just)\s+)*(?:(?:fix|patch|edit|modify|update|write|add|create|delete|remove|repair|change|implement|refactor)\b|"
    r"(?:修复|修改|改动|更新|新增|添加|补充|创建|写入|删除|重构|实现))",
    re.IGNORECASE,
)
_DASH_RESET_PREAMBLE_ONLY_RE = re.compile(
    r"^\s*(?:(?:please|kindly|strictly|note|important|for[\s-]+now|right[\s-]+now|currently|"
    r"in[\s-]+this[\s-]+(?:session|task|run|pass)|"
    r"请(?:注意)?(?!问|教)|注意|务必|千万|一定|严格|全程|一律|始终|绝对|切记|暂时|先)[\s,:;-]*)*$",
    re.IGNORECASE,
)


_HUMAN_AUTH_PREREQ_ANTECEDENT_RE = re.compile(
    rf"^\s*[,;:，；：]?\s*(?:(?:and|or|but|yet|then)\s+)?(?:"
    rf"{_EN_AUTH_PREREQ_TAIL_PAT}"
    r"|(?:在\s*)?(?:未|没|没有)(?:经|获|获得|得到|取得|拿到|收到)?[^，,。！？!?\n；;]{0,16}?(?:批准|授权|许可|同意|确认|指示|指令|批示)(?:前|之前|以前|时)?"
    r")\s*[,，;；:：\-]*\s*$",
    re.IGNORECASE,
)


_SYMPTOM_NOUN_TOKEN_RE = re.compile(
    r"\b(?:bugs?|regressions?|issues?|defects?|problems?|failures?|errors?|glitches?|flaws?)\b",
    re.IGNORECASE,
)
_SYMPTOM_REL_PRON_SPACE_RE = re.compile(
    r"\b(?:where|that|which|when)\s+",
    re.IGNORECASE,
)
_ZH_FIX_SYMPTOM_VERB_RE = re.compile(r"(?:修复|解决|修正|订正|纠正)")
_ZH_SYMPTOM_SUFFIX_HEAD_RE = re.compile(
    r"^[^，,。！？!?\n；;\-]{0,28}?的\s*(?:bug|问题|缺陷|漏洞|故障|异常|错误|现象|情况)",
    re.IGNORECASE,
)


def _is_postposed_conditional(prefix_text: str, cond_m: re.Match[str]) -> bool:
    cond_lead = cond_m.group(0).lstrip()
    if re.match(r"^(?:[,;:，；：]|(?:and|or|but|yet|then)\b)", cond_lead, re.IGNORECASE):
        return False
    raw_before = prefix_text[: cond_m.start()].rstrip()
    if not raw_before or raw_before.endswith((",", "，", ";", "；", ":", "：")):
        return False
    before_s = raw_before.strip(" \t,，;；:：")
    if not before_s:
        return False
    return not bool(
        re.search(
            r"(?:^(?:and|or|but|yet|then|并且|而且|同时|且|但是|但|不过|然而)$|"
            r"(?:\b(?:and|or|but|yet|then)|(?:并且|而且|同时|且|但是|但|不过|然而))\s*$)",
            before_s,
            re.IGNORECASE,
        )
    )


def _line_starts_unconditional_readonly(line_s: str) -> bool:
    rem = re.sub(
        r"^(?:(?:please|kindly|strictly|note|important|for[\s-]+now|right[\s-]+now|currently|in[\s-]+this[\s-]+(?:session|task|run|pass))[\s,:;-]+)+",
        "",
        line_s.strip(),
        flags=re.IGNORECASE,
    )
    if _STANDALONE_READONLY_MODE_TOKEN_RE.fullmatch(rem.rstrip(".!?;。！？；")):
        return True
    return bool(_UNCONDITIONAL_READONLY_OVERRIDE_RE.match(rem))


_COMMA_LIKE_SEP_RE = re.compile(r"[,，;；:：]")
_SEMI_COLON_SEP_RE = re.compile(r"[;；:：]")
_MODE_PHRASE_LOC_RE = re.compile(
    r"(?:(?:read[\s-]?only|readonly)\s+mode\b|只读模式(?:(?:下|中)?(?:\s*(?:运行|执行|工作|操作))?)?)",
    re.IGNORECASE,
)
_EN_ANCHORED_MODE_LEAD_RE = re.compile(
    r"(?:[\[\(【（]|\s*(?:please|kindly|strictly|always|only|exclusively)\b)",
    re.IGNORECASE,
)
_ZH_UNANCHORED_MODE_LEAD_RE = re.compile(r"(?:请(?!问|教)|务必|严格|全程)")
_HAS_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_NON_SPACE_HORIZ_WS_RE = re.compile(r"[^\S\n ]")
_HORIZ_SPACE_RUN_RE = re.compile(r"[^\S\n]{2,}")
_MULTI_BLANK_LINE_RUN_RE = re.compile(r"\n(?:[ \t]*\n){2,}")
_BARE_READONLY_TOKEN_RE = re.compile(r"^(?:read[\s-]?only|readonly|只读)$", re.IGNORECASE)
_EXPLICIT_THEN_RE = re.compile(r"(?:\bthen\s+\S|(?:则|那么|就)\s*\S)", re.IGNORECASE)
_EN_SCOPED_PREP_TARGET_UNIT_PAT = (
    r"(?:"
    r"[`'\"(\[]*(?:(?:\.{0,2}/)+[a-z0-9_.*-]+(?:/[a-z0-9_.*-]*)*|[a-z0-9_.*-]+(?:/[a-z0-9_.*-]*|\.[a-z0-9_]{1,12}))[`'\")\]]*"
    r"|[`'][a-z0-9_./*-]+[`']"
    r"|(?:(?:the|these|those|any|all|every)\s+)?(?:other|unrelated|external|outside|remaining|rest\s+of(?:\s+the)?|existing|legacy|unchanged|untouched|upstream|downstream|third[\s-]+party|vendor(?:ed)?|generated)\b[^,，]{0,36}"
    r"|(?:(?:the|this|that|these|those|any|all|our|existing)\s+)?(?:tests?|testing|unit[\s-]+tests?|docs?|documentation|readmes?|changelogs?|benchmarks?|migrations?|configs?|configurations?|schemas?|fixtures?|examples?|samples?|scripts?|ci|workflows?|manifests?|lockfiles?)(?:\s+(?:files?|directories|directory|folders?|suites?|cases?))?"
    rf"|(?:(?:the|this|that|these|those)\s+)?(?:(?!(?:this|the|our|current|present|entire|whole|all|any|every|local|project|repo|repository|git|source|working|current|main)\b){_EN_HYPHEN_WORD_PAT}\s+){{1,2}}(?:modules?|components?|packages?|layers?|subsystems?|services?|adapters?|handlers?|endpoints?|functions?|methods?|classes|directories|directory|folders?|branches?)"
    r"|(?:modules?|components?|packages?|functions?|methods?|classes|files?|directories|directory|folders?|branches?|paths?)\s+[`'\"]?[a-z0-9_./-]+[`'\"]?"
    r")"
)
_ZH_SCOPED_PREP_TARGET_PAT = (
    r"(?:"
    r"[^，,]{0,20}?(?:[a-z0-9_.*-]+(?:/[a-z0-9_.*-]*|\.[a-z0-9_]{1,12})|[`'][a-z0-9_./*-]+[`']|[a-z][a-z0-9_-]{1,30})[^，,]{0,20}"
    r"|[^，,]{0,14}?(?:其他|其它|无关|其余|别的|别处|外部|以外|现有|原有|未涉及|测试|单测|用例|文档|说明|配置|基准|脚本|示例|迁移)(?:文件|代码|源码|目录|文件夹|模块|部分|内容|项)?(?:中|内|里|上)?"
    r"|(?!(?:本次|这次|此次|本轮|当前|目前|整个|全仓|仓库|项目|代码库|工作区|工作树|文件系统|所有|全部|任何|一切))[\u4e00-\u9fff]{1,10}(?:模块|组件|子系统|目录|文件夹|分支|函数|接口|类)(?:中|内|里|上)?"
    r")"
)
_SCOPED_PREP_HEAD_RE = re.compile(
    rf"^\s*(?:(?:for|on|in|within|under|inside|regarding|concerning)\s+"
    rf"{_EN_SCOPED_PREP_TARGET_UNIT_PAT}(?:\s*(?:,\s*(?:(?:and|or)\s+)?|\s+(?:and|or|&)\s+){_EN_SCOPED_PREP_TARGET_UNIT_PAT})*"
    rf"|(?:对于|针对|关于|在)\s*{_ZH_SCOPED_PREP_TARGET_PAT})\s*[,，]\s*$",
    re.IGNORECASE,
)
_EN_READONLY_MUT_ACTION_BASE_VERB_PAT = (
    r"(?:set|make|mark|mount|remount|bind|open|configure|expose|switch|flip|toggle|turn|"
    r"change|convert|transition|put|place|lock|flag|declare|define)"
)
_EN_READONLY_STATE_SET_VERB_PAT = (
    r"(?:set|sets|setting|make|makes|making|mark|marks|marking|mount|mounts|mounting|"
    r"remount|remounts|remounting|bind|binds|binding|open|opens|opening|"
    r"configure|configures|configuring|expose|exposes|exposing|switch|switches|switching|"
    r"flip|flips|flipping|toggle|toggles|toggling|turn|turns|turning|"
    r"change|changes|changing|convert|converts|converting|transition|transitions|transitioning|"
    r"put|puts|putting|place|places|placing|lock|locks|locking|flag|flags|flagging|"
    r"declare|declares|declaring|define|defines|defining)"
)
_EN_RESOURCE_PRED_TARGET_UNIT_PAT = (
    rf"(?:(?:(?:the|this|that|our|its|your|a|an|local|target|current)\s+)?{_EN_SPECIFIC_FILE_OR_PATH_TARGET_PAT}"
    rf"|(?:(?!(?:and|or|but|then|so|read[\s-]?only|readonly)\b)[`'\"(\[]*[a-z0-9_./-]+[`'\")\]]*\s+){{0,3}}"
    rf"[`'\"(\[]*{_EN_READONLY_RESOURCE_TARGET_NOUN_PAT}(?![a-z0-9_./\\-])[`'\")\]]*(?:\s+mode)?)"
)
_EN_SPECIFIC_FILE_PRED_TARGET_UNIT_PAT = (
    rf"(?:(?:the|this|that|our|its|your|a|an|local|target|current)\s+)?{_EN_SPECIFIC_FILE_OR_PATH_TARGET_PAT}"
)
_ZH_READONLY_RESOURCE_TARGET_NOUN_PAT = (
    r"(?:数据库|库|表|字段|列|视图|副本|文件系统|分区|卷|磁盘|挂载(?:点)?|目录|文件夹|"
    r"连接|事务|锁|缓存|接口|路由|端点|节点|实例|容器|配置(?:项)?|文件|句柄|流|缓冲(?:区)?|"
    r"桶|存储|用户|角色|令牌|权限|属性|标记|标志|开关|__path_token__|"
    rf"(?<![a-z0-9_./\\~-])(?:~/[a-z0-9_./*-]*|[a-z]:[\\/][a-z0-9_.\\/*-]*|\.[a-z][a-z0-9_.-]{{0,30}}|{_EN_STD_EXTENSIONLESS_REPO_FILE_PAT}(?![a-z0-9_./\\-])|[a-z0-9_][a-z0-9_.-]*(?:[\\/][a-z0-9_.\\/*-]*|\.[a-z][a-z0-9_]{{0,11}})|\.{{1,2}}[\\/][a-z0-9_.\\/*-]*|/[a-z0-9_./*-]+|/(?=[`'\")\]]*(?:$|[\s，,；;：:。！？!?设改置切标挂配保]))))"
)
_ZH_READONLY_STATE_SET_ADV_PAT = r"(?:(?:也|都|均|全|全部|统一|一律|统统|一并|同步|同时)\s*)?"
_ZH_READONLY_STATE_SET_VERB_PAT = (
    r"(?:设为|设置成|设置为|置为|置成|改成|改为|切为|配置为|配置成|挂载为|挂载成|标记为|标为|切换为|切换成|打开为|开启为|保持为)"
)
_RES_PRED_CLAUSE_SEG_SPLIT_RE = re.compile(
    r"(?:[!?;。！？\n；：]|:(?!\d|[/\\])|(?<!\be\.g)(?<!\bi\.e)(?<!\betc)(?<!\bvs)(?<!\bcf)\.(?![\w/\\]|\./)|(?:\s+--?\s+|(?<!\s)--|--(?![a-zA-Z0-9_]))|[—–])",
    re.IGNORECASE,
)
_EN_RES_PRED_GOV_VERB_RE = re.compile(
    rf"\b(?:(?P<state_v>{_EN_READONLY_STATE_SET_VERB_PAT})|(?P<treat_v>treat|treats|treating))\b",
    re.IGNORECASE,
)
_EN_RES_PRED_TARGET_UNIT_RE = re.compile(
    rf"\s*{_EN_RESOURCE_PRED_TARGET_UNIT_PAT}",
    re.IGNORECASE,
)
_EN_SPECIFIC_FILE_PRED_TARGET_UNIT_RE = re.compile(
    rf"\s*{_EN_SPECIFIC_FILE_PRED_TARGET_UNIT_PAT}",
    re.IGNORECASE,
)
_EN_RES_PRED_LIST_SEP_RE = re.compile(
    r"(?:\s*,\s*(?:(?:and|or|&)\s+)?|\s+(?:and|or|&)\s+)",
    re.IGNORECASE,
)
_EN_RES_PRED_RO_TAIL_RE = re.compile(
    r"\s*(?:(?:to(?:\s+be)?|as|into|in)\s*)?(?P<ro>read[\s-]?only|readonly)(?![a-z0-9_])",
    re.IGNORECASE,
)
_EN_RES_PRED_SHARED_GOV_CONT_RE = re.compile(
    rf"(?:\s*,\s*(?:(?:and|or|&)\s+)?|\s+(?:and|or|&)\s+)(?!(?:{_EN_READONLY_STATE_SET_VERB_PAT}|treat|treats|treating)\b)",
    re.IGNORECASE,
)
_EN_FAST_RO_CHECK_RE = re.compile(r"read[\s-]?only|readonly", re.IGNORECASE)
_ZH_RES_PRED_RO_CLAUSE_RE = re.compile(
    rf"(?:(?:把|将|对|让|使)\s*(?!(?:当前|目前|本次|这次|此次|本轮|整个)?\s*(?:模式|会话|任务|运行|执行|过程|流程)\s*{_ZH_READONLY_STATE_SET_ADV_PAT}{_ZH_READONLY_STATE_SET_VERB_PAT})[^，,。！？!?\n；;：:]{{0,28}}?{_ZH_READONLY_RESOURCE_TARGET_NOUN_PAT}|{_ZH_READONLY_RESOURCE_TARGET_NOUN_PAT})\s*{_ZH_READONLY_STATE_SET_ADV_PAT}{_ZH_READONLY_STATE_SET_VERB_PAT}\s*(?P<ro>只读)(?!模式|视图|副本|权限|状态|连接|字段|属性|事务|节点|库|表|列|缓存|锁|挂载|文件|目录|配置|接口|路由|开关|标记|标志|用户|角色|令牌)",
    re.IGNORECASE,
)


def _collect_readonly_resource_predicate_ro_starts(text: str) -> set[int]:
    has_en_ro = bool(_EN_FAST_RO_CHECK_RE.search(text))
    has_zh_ro = "只读" in text
    if not has_en_ro and not has_zh_ro:
        return set()
    ro_starts: set[int] = set()
    seg_start = 0
    bounds = [m.span() for m in _RES_PRED_CLAUSE_SEG_SPLIT_RE.finditer(text)] + [(len(text), len(text))]
    for b0, b1 in bounds:
        if b0 > seg_start:
            seg = text[seg_start:b0]
            if has_en_ro and _EN_FAST_RO_CHECK_RE.search(seg):
                scan_pos = 0
                while scan_pos < len(seg):
                    vm = _EN_RES_PRED_GOV_VERB_RE.search(seg, scan_pos)
                    if vm is None:
                        break
                    unit_re = (
                        _EN_SPECIFIC_FILE_PRED_TARGET_UNIT_RE
                        if vm.group("treat_v") is not None
                        else _EN_RES_PRED_TARGET_UNIT_RE
                    )
                    pos = vm.end()
                    max_consumed = pos
                    while True:
                        um = unit_re.match(seg, pos)
                        if um is None:
                            break
                        pos = um.end()
                        max_consumed = pos
                        while True:
                            sm = _EN_RES_PRED_LIST_SEP_RE.match(seg, pos)
                            if sm is None:
                                break
                            um2 = unit_re.match(seg, sm.end())
                            if um2 is None:
                                break
                            pos = um2.end()
                            max_consumed = pos
                        rm = _EN_RES_PRED_RO_TAIL_RE.match(seg, pos)
                        if rm is None:
                            break
                        ro_starts.add(seg_start + rm.start("ro"))
                        pos = rm.end()
                        max_consumed = pos
                        cm = _EN_RES_PRED_SHARED_GOV_CONT_RE.match(seg, pos)
                        if cm is None:
                            break
                        pos = cm.end()
                    scan_pos = max(vm.end(), max_consumed)
            if has_zh_ro and "只读" in seg:
                for zm in _ZH_RES_PRED_RO_CLAUSE_RE.finditer(seg):
                    ro_starts.add(seg_start + zm.start("ro"))
        seg_start = b1
    return ro_starts


def _unwrap_open_conditional_newlines(norm: str) -> str:
    if "\n" not in norm:
        return norm
    raw_lines = norm.split("\n")
    out: list[str] = [raw_lines[0]]
    cur_tail_start = 0
    cur_cond_start = -1
    cur_cond_end = -1
    cur_cond_lead = ""
    cur_postposed_closed = False
    cur_explicit_then_closed = False
    cur_scanned_to = 0

    def _compute_postposed(buf: str, c_start: int, c_lead: str) -> bool:
        if re.match(r"^(?:[,;:，；：]|(?:and|or|but|yet|then)\b)", c_lead.lstrip(), re.IGNORECASE):
            return False
        win_start = max(cur_tail_start, c_start - 64)
        raw_bef = buf[win_start:c_start].rstrip()
        if not raw_bef and win_start > cur_tail_start:
            raw_bef = "x"
        if not raw_bef or raw_bef.endswith((",", "，", ";", "；", ":", "：")):
            return False
        bef_s = raw_bef.strip(" \t,，;；:：")
        return bool(bef_s) and not bool(
            re.search(
                r"(?:^(?:and|or|but|yet|then|并且|而且|同时|且|但是|但|不过|然而)$|"
                r"(?:\b(?:and|or|but|yet|then)|(?:并且|而且|同时|且|但是|但|不过|然而))\s*$)",
                bef_s,
                re.IGNORECASE,
            )
        )

    def _sync_tail_state(buf: str, *, reset: bool = False) -> None:
        nonlocal cur_tail_start, cur_cond_start, cur_cond_end, cur_cond_lead
        nonlocal cur_postposed_closed, cur_explicit_then_closed, cur_scanned_to
        if reset:
            cur_tail_start = 0
            cur_cond_start = -1
            cur_cond_end = -1
            cur_cond_lead = ""
            cur_postposed_closed = False
            cur_explicit_then_closed = False
            cur_scanned_to = 0
        b_scan = max(cur_tail_start, cur_scanned_to - 12)
        b_ms = list(_OVERRIDE_SENT_BREAK_RE.finditer(buf, b_scan))
        fresh_sentence = reset
        if b_ms:
            cur_tail_start = b_ms[-1].end()
            cur_cond_start = -1
            cur_cond_end = -1
            cur_cond_lead = ""
            cur_postposed_closed = False
            cur_explicit_then_closed = False
            fresh_sentence = True
        if fresh_sentence:
            tail_sub = buf[cur_tail_start:]
            c_ms = list(_CONDITIONAL_SENT_ANTECEDENT_RE.finditer(tail_sub))
            if c_ms:
                last_c = c_ms[-1]
                cur_cond_start = cur_tail_start + last_c.start()
                cur_cond_end = cur_tail_start + last_c.end()
                cur_cond_lead = last_c.group(0)
                cur_postposed_closed = _compute_postposed(buf, cur_cond_start, cur_cond_lead)
                cur_explicit_then_closed = bool(_EXPLICIT_THEN_RE.search(buf, cur_cond_end))
        else:
            c_scan = max(cur_tail_start, cur_scanned_to - 48)
            if c_scan == cur_tail_start:
                tail_sub = buf[cur_tail_start:]
                c_ms = list(_CONDITIONAL_SENT_ANTECEDENT_RE.finditer(tail_sub))
                if c_ms:
                    last_c = c_ms[-1]
                    cur_cond_start = cur_tail_start + last_c.start()
                    cur_cond_end = cur_tail_start + last_c.end()
                    cur_cond_lead = last_c.group(0)
                    cur_postposed_closed = _compute_postposed(buf, cur_cond_start, cur_cond_lead)
                    cur_explicit_then_closed = bool(_EXPLICIT_THEN_RE.search(buf, cur_cond_end))
            else:
                c_ms = list(_CONDITIONAL_SENT_ANTECEDENT_RE.finditer(buf, c_scan))
                if c_ms:
                    last_c = c_ms[-1]
                    cur_cond_start = last_c.start()
                    cur_cond_end = last_c.end()
                    cur_cond_lead = last_c.group(0)
                    cur_postposed_closed = _compute_postposed(buf, cur_cond_start, cur_cond_lead)
                    cur_explicit_then_closed = bool(_EXPLICIT_THEN_RE.search(buf, cur_cond_end))
                elif cur_cond_end >= 0 and not cur_explicit_then_closed:
                    t_scan = max(cur_cond_end, cur_scanned_to - 16)
                    if _EXPLICIT_THEN_RE.search(buf, t_scan):
                        cur_explicit_then_closed = True
        cur_scanned_to = len(buf)

    _sync_tail_state(out[-1].rstrip(), reset=True)
    for nxt in raw_lines[1:]:
        prev_r = out[-1].rstrip()
        if len(prev_r) < cur_scanned_to:
            _sync_tail_state(prev_r, reset=True)
        elif len(prev_r) > cur_scanned_to:
            _sync_tail_state(prev_r, reset=False)
        nxt_s = nxt.strip()
        if (
            not prev_r
            or not nxt_s
            or re.match(r"^(?:[-*+#>]|\d+[.)]\s)", nxt_s)
            or prev_r.endswith(("!", "?", ";", ":", "。", "！", "？", "；", "："))
            or re.search(r"(?<!\be\.g)(?<!\bi\.e)(?<!\betc)(?<!\bvs)(?<!\bcf)\.(?!\w)\s*$", prev_r[-12:], re.IGNORECASE)
        ):
            out.append(nxt)
            _sync_tail_state(out[-1].rstrip(), reset=True)
            continue
        if cur_cond_end < 0:
            out.append(nxt)
            _sync_tail_state(out[-1].rstrip(), reset=True)
            continue
        after_cond_end_char = prev_r[-1] if len(prev_r) > cur_cond_end else ""
        nxt_is_standalone_ro = _line_starts_unconditional_readonly(nxt_s)
        should_join = False
        if cur_postposed_closed or cur_explicit_then_closed:
            should_join = not nxt_is_standalone_ro
        elif after_cond_end_char in (",", "，"):
            if not _STANDALONE_READONLY_MODE_TOKEN_RE.fullmatch(nxt_s.rstrip(".!?;。！？；")):
                if not nxt_is_standalone_ro:
                    should_join = True
                else:
                    after_cond = prev_r[cur_cond_end:]
                    comma_parts = re.split(r"[,，]", after_cond[:-1])
                    should_join = len(comma_parts) <= 1 or not any(
                        _CONSEQUENT_MUT_IMP_LEAD_RE.search(seg) or _has_compound_mutation_intent([seg])
                        for seg in comma_parts[1:]
                    )
        else:
            should_join = not nxt_is_standalone_ro
        if should_join:
            out[-1] = prev_r + " " + nxt_s
            _sync_tail_state(out[-1].rstrip(), reset=False)
        else:
            out.append(nxt)
            _sync_tail_state(out[-1].rstrip(), reset=True)
    return "\n".join(out)


_PROHIB_OR_READONLY_SIGNAL_RE = re.compile(
    r"(?:only|\bno|\bzero|\bnot\b|n't|\bnever\b|\bcannot\b|\bnothing\b|\bnone\b|\bneither\b|"
    r"\bwithout\b|\brefrain\b|\bleave\b|\bkeep\b|forbid|prohibit|disallow|"
    r"\b(?:unchanged|untouched|unmodified|unaltered|intact|as[\s-]+(?:it[\s-]+is|they[\s-]+are|is|(?:(?:you|we|i)[\s-]+)?found(?:\b|[\s-]+(?:it|them))))\b|"
    r"off[\s-]+limits|out[\s-]+of[\s-]+(?:scope|bounds)|[只仅限不未禁勿无零别原维保])",
    re.IGNORECASE,
)


_OVERRIDE_MATCH_LEAD_RE = re.compile(
    r"^(?:[,，]\s*(?:(?:and|but|however|yet)\b|(?:但是|但|不过|然而|只是|并且|而且|同时|且))\s*|[\s.!?;:。！？\n；：，,—–\-（(\[]+)+",
    re.IGNORECASE,
)


def _has_unconditional_readonly_override(
    norm: str,
    *,
    _res_pred_cache: dict[str, set[int]] | None = None,
    _full_context: str | None = None,
) -> bool:
    if not _PROHIB_OR_READONLY_SIGNAL_RE.search(norm):
        return False
    chk = (
        _unwrap_wrapped_prohibitions(_unwrap_open_conditional_newlines(norm))
        if "\n" in norm
        else norm
    )
    break_ms_all = list(_OVERRIDE_SENT_BREAK_RE.finditer(chk))
    break_starts = [b.start() for b in break_ms_all]
    break_ends = [b.end() for b in break_ms_all]
    adv_ms_all = list(_OVERRIDE_ADVERSATIVE_RESET_RE.finditer(chk))
    adv_ends = [a.end() for a in adv_ms_all]
    dash_ms_all = list(_OVERRIDE_DASH_SEP_RE.finditer(chk))
    dash_ends = [d.end() for d in dash_ms_all]

    # Partition `chk` once into disjoint `(eff_start .. next_boundary)` segments (sum of lengths == len(chk), O(N))
    # so `^`-anchored `_CONDITIONAL_SENT_ANTECEDENT_RE` matches after sentence breaks and `, but` resets identically!
    seg_bounds = sorted({0, len(chk), *break_ends, *adv_ends})
    cond_tuples: list[tuple[int, int, str]] = []
    for si in range(len(seg_bounds) - 1):
        s0, s1 = seg_bounds[si], seg_bounds[si + 1]
        if s1 > s0:
            for cm in _CONDITIONAL_SENT_ANTECEDENT_RE.finditer(chk[s0:s1]):
                cond_tuples.append((s0 + cm.start(), s0 + cm.end(), cm.group(0)))
    cond_ends = [ct[1] for ct in cond_tuples]

    comma_like_pos = [p.start() for p in _COMMA_LIKE_SEP_RE.finditer(chk)]
    comma_only_pos = [i for i in comma_like_pos if chk[i] in (",", "，")]
    then_pos = [t.start() for t in _EXPLICIT_THEN_RE.finditer(chk)]
    sym_nouns: list[tuple[int, int]] | None = None
    sym_noun_starts: list[int] = []
    rel_prons: list[tuple[int, int]] | None = None
    rel_pron_ends: list[int] = []
    zh_fix_starts: list[int] | None = None
    hyphen_pos: list[int] | None = None
    res_pred_ro_starts: set[int] | None = None
    zh_mode_leads: list[tuple[int, int]] | None = None
    zh_mode_lead_starts: list[int] = []
    last_mut_end_by_sent: dict[tuple[int, int], int] = {}
    all_resets_sorted = sorted(
        [(a.start(), a.end()) for a in adv_ms_all] + [(d.start(), d.end()) for d in dash_ms_all]
    )
    all_reset_ends = [r[1] for r in all_resets_sorted]

    def _get_last_mut_end_in_sentence(s_start: int, s_end: int) -> int:
        s_key = (s_start, s_end)
        cached_end = last_mut_end_by_sent.get(s_key)
        if cached_end is not None:
            return cached_end
        lo = bisect.bisect_right(all_reset_ends, s_start)
        hi = bisect.bisect_left(all_reset_ends, s_end)
        seg_ranges: list[tuple[int, int, int]] = []
        cur_sym = s_start
        cur_raw = s_start
        for r_i in range(lo, hi):
            r_st, r_en = all_resets_sorted[r_i]
            if r_st >= cur_sym:
                seg_ranges.append((cur_sym, cur_raw, r_st))
                cur_sym = r_en
                cur_raw = r_st
        seg_ranges.append((cur_sym, cur_raw, s_end))
        found_end = -1
        for _sym_p, raw_p, seg_e in reversed(seg_ranges):
            span_txt = chk[raw_p:seg_e]
            if span_txt.strip() and _has_compound_mutation_intent([span_txt]):
                found_end = seg_e
                break
        last_mut_end_by_sent[s_key] = found_end
        return found_end

    def _same_sentence_has_following_mut(s_start: int, sym_s: int, m_end: int, s_end: int) -> bool:
        rem_s = chk[m_end:s_end]
        if not rem_s.strip():
            return False
        skip_m = _OVERRIDE_NEG_ENUM_TAIL_SKIP_RE.match(rem_s)
        if skip_m is not None:
            post_enum = rem_s[skip_m.end() :]
            return bool(post_enum.strip()) and _has_compound_mutation_intent([post_enum])
        return sym_s < _get_last_mut_end_in_sentence(s_start, s_end)

    for m in _UNCONDITIONAL_READONLY_OVERRIDE_RE.finditer(chk):
        m_text = m.group(0)
        lead_m = _OVERRIDE_MATCH_LEAD_RE.match(m_text)
        body_start = m.start() + (lead_m.end() if lead_m else 0)
        if _BARE_READONLY_TOKEN_RE.fullmatch(chk[body_start : m.end()].strip()):
            if res_pred_ro_starts is None:
                if _res_pred_cache is not None and chk in _res_pred_cache:
                    res_pred_ro_starts = _res_pred_cache[chk]
                else:
                    res_pred_ro_starts = _collect_readonly_resource_predicate_ro_starts(chk)
                    if _res_pred_cache is not None:
                        _res_pred_cache[chk] = res_pred_ro_starts
            if body_start in res_pred_ro_starts:
                continue
        b_idx = bisect.bisect_right(break_ends, body_start)
        sent_start = break_ends[b_idx - 1] if b_idx > 0 else 0

        eff_start = sent_start
        a_idx = bisect.bisect_right(adv_ends, body_start) - 1
        if a_idx >= 0 and adv_ms_all[a_idx].start() >= sent_start:
            eff_start = adv_ms_all[a_idx].end()

        sym_start = eff_start
        d_idx = bisect.bisect_right(dash_ends, body_start) - 1
        if d_idx >= 0 and dash_ms_all[d_idx].start() >= eff_start:
            sym_start = dash_ms_all[d_idx].end()

        p_idx = bisect.bisect_left(comma_like_pos, body_start) - 1
        no_comma_start = max(sym_start, (comma_like_pos[p_idx] + 1) if p_idx >= 0 else sym_start)
        if sym_nouns is None:
            sym_nouns = [(sm.start(), sm.end()) for sm in _SYMPTOM_NOUN_TOKEN_RE.finditer(chk)]
            sym_noun_starts = [sn[0] for sn in sym_nouns]
            rel_prons = [(rm.start(), rm.end()) for rm in _SYMPTOM_REL_PRON_SPACE_RE.finditer(chk)]
            rel_pron_ends = [rp[1] for rp in rel_prons]
        assert rel_prons is not None
        sn_i = bisect.bisect_left(sym_noun_starts, no_comma_start)
        rp_i = bisect.bisect_right(rel_pron_ends, body_start) - 1
        if sn_i < len(sym_nouns) and rp_i >= 0 and sym_nouns[sn_i][1] <= rel_prons[rp_i][0]:
            continue
        mode_m = _MODE_PHRASE_LOC_RE.search(chk, body_start, m.end())
        if mode_m is not None:
            has_explicit_mode_lead = (
                _EN_ANCHORED_MODE_LEAD_RE.match(chk, sym_start, mode_m.start()) is not None
            )
            if not has_explicit_mode_lead:
                if zh_mode_leads is None:
                    zh_mode_leads = [
                        (lm.start(), lm.end()) for lm in _ZH_UNANCHORED_MODE_LEAD_RE.finditer(chk)
                    ]
                    zh_mode_lead_starts = [p[0] for p in zh_mode_leads]
                zm_i = bisect.bisect_left(zh_mode_lead_starts, sym_start)
                if zm_i < len(zh_mode_leads) and zh_mode_leads[zm_i][1] <= mode_m.start():
                    has_explicit_mode_lead = True
            if not has_explicit_mode_lead:
                tail_after_mode = chk[mode_m.end() : min(len(chk), mode_m.end() + 128)]
                is_zh_mode = "只读" in mode_m.group(0)
                guard_pat = _ZH_MODE_CAUSAL_SYMPTOM_AHEAD_PAT if is_zh_mode else _EN_MODE_CAUSAL_SYMPTOM_AHEAD_PAT
                if not re.match(guard_pat, tail_after_mode, re.IGNORECASE):
                    continue
        if _ZH_SYMPTOM_SUFFIX_HEAD_RE.search(chk[m.end() : m.end() + 48]):
            if zh_fix_starts is None:
                zh_fix_starts = [zm.start() for zm in _ZH_FIX_SYMPTOM_VERB_RE.finditer(chk)]
                hyphen_pos = [hm.start() for hm in re.finditer(r"-", chk)]
            assert hyphen_pos is not None
            zf_i = bisect.bisect_left(zh_fix_starts, body_start) - 1
            if zf_i >= 0 and zh_fix_starts[zf_i] >= no_comma_start:
                hy_i = bisect.bisect_left(hyphen_pos, body_start) - 1
                if hy_i < 0 or hyphen_pos[hy_i] < zh_fix_starts[zf_i]:
                    continue
        if (body_start - sym_start) <= 96 and _SCOPED_PREP_HEAD_RE.fullmatch(chk[sym_start:body_start]):
            continue
        if (
            re.match(r"^[,，]\s*(?:and\b|(?:并且|而且|同时|且))", m_text, re.IGNORECASE)
            and _CONSEQUENT_MUT_IMP_LEAD_RE.search(chk[sym_start : min(body_start, sym_start + 64)])
            and not re.match(
                r"^(?:(?:please|kindly|strictly)\s+)*(?:do[\s-]+not|don't|must[\s-]+not|mustn't|should[\s-]+not|shouldn't|will[\s-]+not|won't|never|cannot|can't|no\b|zero\b|nothing\b|none\b|neither\b|not\b|refrain\b|leave\b|keep\b|read[\s-]?only\b|readonly\b|只读|禁止|不要|不得|不许|不准|不允许|不准许|不容许|切勿|请勿|不可|严禁|勿|别|不|无|零)",
                chk[body_start : m.end()].lstrip(),
                re.IGNORECASE,
            )
        ):
            continue

        c_idx = bisect.bisect_right(cond_ends, body_start) - 1
        if c_idx >= 0 and cond_tuples[c_idx][0] >= eff_start:
            c_start, c_end, c_grp = cond_tuples[c_idx]
            if (body_start - c_start) <= 180 and _HUMAN_AUTH_PREREQ_ANTECEDENT_RE.fullmatch(
                chk[c_start:body_start]
            ):
                sent_end = break_starts[b_idx] if b_idx < len(break_starts) else len(chk)
                if _same_sentence_has_following_mut(sent_start, sym_start, m.end(), sent_end):
                    continue
                return True
            cond_lead = c_grp.lstrip()
            if re.match(r"^(?:[,;:，；：]|(?:and|or|but|yet|then)\b)", cond_lead, re.IGNORECASE):
                postposed_c = False
            else:
                w_start = max(eff_start, c_start - 64)
                raw_bef = chk[w_start:c_start].rstrip()
                if not raw_bef and w_start > eff_start:
                    raw_bef = "x"
                if not raw_bef or raw_bef.endswith((",", "，", ";", "；", ":", "：")):
                    postposed_c = False
                else:
                    bef_s = raw_bef.strip(" \t,，;；:：")
                    postposed_c = bool(bef_s) and not bool(
                        re.search(
                            r"(?:^(?:and|or|but|yet|then|并且|而且|同时|且|但是|但|不过|然而)$|"
                            r"(?:\b(?:and|or|but|yet|then)|(?:并且|而且|同时|且|但是|但|不过|然而))\s*$)",
                            bef_s,
                            re.IGNORECASE,
                        )
                    )
            dash_reset = False
            di = bisect.bisect_right(dash_ends, body_start) - 1
            if di >= 0 and dash_ms_all[di].start() >= c_end:
                d_m = dash_ms_all[di]
                if (body_start - d_m.end()) <= 128 and _DASH_RESET_PREAMBLE_ONLY_RE.fullmatch(
                    chk[d_m.end() : body_start]
                ):
                    has_comma_before_d = (
                        bisect.bisect_left(comma_only_pos, d_m.start())
                        > bisect.bisect_left(comma_only_pos, c_end)
                    )
                    has_then_before_d = (
                        bisect.bisect_left(then_pos, d_m.start())
                        > bisect.bisect_left(then_pos, c_end)
                    )
                    if postposed_c or has_comma_before_d or has_then_before_d:
                        dash_reset = True
            if not dash_reset:
                continue
        sent_end = break_starts[b_idx] if b_idx < len(break_starts) else len(chk)
        if _same_sentence_has_following_mut(sent_start, sym_start, m.end(), sent_end):
            continue
        if _ZH_BARE_BU_L0_MATCH_HEAD_RE.match(chk[body_start : m.end()]):
            if _is_bare_bu_fault_symptom_prefix(chk, sent_start, body_start):
                continue
            local_bu_clause = chk[no_comma_start : m.end()]
            has_bu_dir_frame = bool(_ZH_EXPLICIT_DIRECTIVE_FRAME_RE.search(local_bu_clause))
            has_sent_inspect_cue = bool(_ZH_READ_INSPECT_CUE_RE.search(chk[no_comma_start:sent_end]))
            before_bu = chk[:no_comma_start].rstrip(" \t,，;；:：")
            after_bu = chk[m.end() :].strip()
            if after_bu and _has_compound_mutation_intent([after_bu]):
                continue
            if (
                before_bu
                and not has_bu_dir_frame
                and not has_sent_inspect_cue
                and not _ZH_TOPIC_PREAMBLE_HEAD_RE.match(before_bu)
                and not re.search(r"(?:改为|改成|切换(?:为|到)|进入|其实|更正|算了)\s*$", before_bu)
                and _has_compound_mutation_intent([before_bu])
            ):
                continue
            full_ctx_l0 = _full_context if _full_context is not None else chk
            if (
                _ZH_BARE_BU_IO_SYMPTOM_VERB_RE.search(local_bu_clause)
                and not has_bu_dir_frame
                and not _ZH_READ_INSPECT_CUE_RE.search(full_ctx_l0)
            ):
                continue
        return True
    return False
_EXPLICIT_READONLY_DIRECTIVE_RE = _LazyRegex(
    rf"(?<![a-z0-9_])(?:read[\s-]?only|readonly)(?![a-z0-9_]){_EN_NOT_READONLY_FEATURE_MOD_NOUN_PAT}{_STRICT_FOLLOWING_CLAUSE_MUT_REJECT_LOOKAHEAD}"
    rf"|(?<![a-z0-9_]){_READ_VERBS_PAT}[\s-]+only(?![a-z0-9_]){_EN_NOT_READONLY_FEATURE_MOD_NOUN_PAT}"
    rf"|(?<![a-z0-9_])only[\s-]+{_READ_VERBS_PAT}(?![a-z0-9_])"
    rf"|(?<![a-z0-9_])(?:(?:make|perform|apply|introduce|produce)[ \t-]+)?(?:no|zero)[\s-]+(?:(?!other\b|unrelated\b){_BLANKET_L1_DET_OR_MOD_PAT}[ \t-]+)*{_CHANGE_NOUNS_PAT}(?:[ \t-]+of[ \t-]+any[ \t-]+(?:kind|sort|type|form|nature))?(?:[ \t-]+(?:to|in|into|on|across|within|inside|throughout)[ \t-]+{_EN_BLANKET_PROHIB_OBJ_UNIT_PAT}|(?![ \t-]+(?:to|in|into|on|across|within|inside|throughout)\b))(?![a-z0-9_])(?!{_EN_SCOPE_EXCL_AFTER_PAT})"
    rf"|(?:^|[.!?;。！？\n；]|,\s*(?:and\s+)?)\s*(?:(?:please|kindly|strictly)\s+)*(?:nothing|none[ \t-]+of[ \t-]+{_PASSIVE_COORD_TARGET_PAT}|(?:no|zero|neither|not[ \t-]+(?:even[ \t-]+)?(?:a|an|one|any)(?:[ \t-]+single)?)[ \t-]+{_PASSIVE_COORD_TARGET_PAT})[\s-]+(?:should|must|may|shall|ought[ \t-]+to|is[ \t-]+to|are[ \t-]+to)[ \t-]+(?:ever[ \t-]+)?be[ \t-]+{_PASSIVE_MUT_PARTICIPLES_PAT}(?![a-z0-9_])(?!{_EN_SCOPE_EXCL_AFTER_PAT})"
    rf"|(?:^|[.!?;。！？\n；])[ \t]*(?:(?:please|kindly|strictly)[ \t]+)*(?:(?:even[ \t-]+(?:a|an|one)(?:[ \t-]+single)?[ \t-]+)?{_PASSIVE_COORD_TARGET_PAT}[ \t-]+(?:(?:should[\s-]+not|shouldn't|must[\s-]+not|mustn't|may[\s-]+not|shall[\s-]+not|is[\s-]+not[ \t-]+to|are[\s-]+not[ \t-]+to|ought[\s-]+not[ \t-]+to)[ \t-]+(?:ever[ \t-]+)?be[ \t-]+{_PASSIVE_MUT_PARTICIPLES_PAT}|(?:is|are)[ \t-]+(?:(?:strictly|completely|totally|entirely)[ \t-]+)?(?:not[ \t-]+(?:allowed|permitted|authorized|authorised)(?:[ \t-]+to[ \t-]+be[ \t-]+{_PASSIVE_MUT_PARTICIPLES_PAT})?|forbidden|prohibited|disallowed|off[ \t-]+limits|out[ \t-]+of[ \t-]+(?:scope|bounds))|(?:(?:(?:must|should|shall|may|will|can|ought[ \t-]+to|is[ \t-]+to|are[ \t-]+to|need(?:s)?[ \t-]+to)[ \t-]+(?:(?:always|strictly|completely|entirely)[ \t-]+)?(?:remains?|stays?|be(?:[ \t-]+(?:kept|left))?))|(?:(?:always|strictly)[ \t-]+)?(?:remains?|stays?))[ \t-]+{_UNCHANGED_STATE_COMP_PAT})|(?:{_EN_BLANKET_MUT_GERUND_COORD_PAT}(?:[ \t-]+(?:(?:to|into|onto|in|on)[ \t-]+)?(?:disk|anything|everything|{_PASSIVE_COORD_TARGET_PAT}))?|(?:making|performing|applying|introducing|producing|doing|creating|saving)[ \t-]+(?:(?!other\b|unrelated\b){_BLANKET_L1_DET_OR_MOD_PAT}[ \t-]+)*{_CHANGE_NOUNS_PAT}(?:[ \t-]+of[ \t-]+any[ \t-]+(?:kind|sort|type|form|nature))?(?:[ \t-]+(?:to|in|into|on|across|within|inside|throughout)[ \t-]+{_EN_BLANKET_PROHIB_OBJ_UNIT_PAT}|(?![ \t-]+(?:to|in|into|on|across|within|inside|throughout)\b)))[ \t-]+(?:is|are)[ \t-]+(?:(?:strictly|completely|totally|entirely)[ \t-]+)?(?:not[ \t-]+(?:allowed|permitted|authorized|authorised)|forbidden|prohibited|disallowed|off[ \t-]+limits|out[ \t-]+of[ \t-]+(?:scope|bounds)))(?![a-z0-9_])(?!{_EN_SCOPE_EXCL_AFTER_PAT})"
    rf"|(?<![a-z0-9_]){_EN_NEG_INVERSION_PREP_PAT}[\s-]+(?:(?:may|must|should|shall|can|could|will|would|do|does)[\s-]+(?:you|we|i|the[\s-]+(?:agent|assistant)|agents?)[\s-]+(?:ever[\s-]+)?(?:{_EN_BLANKET_MUT_VERB_COORD_PAT}|(?:make|perform|apply|introduce|produce|do|create|save|commit)[\s-]+(?:(?!other\b|unrelated\b){_BLANKET_L1_DET_OR_MOD_PAT}[ \t-]+)*{_CHANGE_NOUNS_PAT}(?:[ \t-]+of[ \t-]+any[ \t-]+(?:kind|sort|type|form|nature))?(?:[ \t-]+(?:to|in|into|on|across|within|inside|throughout)[ \t-]+{_EN_BLANKET_PROHIB_OBJ_UNIT_PAT}|(?![ \t-]+(?:to|in|into|on|across|within|inside|throughout)\b)))|(?:may|must|should|shall|can|could|will|would|is|are)[\s-]+{_PASSIVE_COORD_TARGET_PAT}[\s-]+(?:ever[\s-]+)?(?:to[\s-]+)?be[\s-]+{_PASSIVE_MUT_PARTICIPLES_PAT})(?![a-z0-9_])(?!{_EN_SCOPE_EXCL_AFTER_PAT})"
    rf"|(?<![a-z0-9_])(?:do[\s-]+not|don't|must[\s-]+not|mustn't|should[\s-]+not|shouldn't|will[\s-]+not|won't|never|cannot|can't|please[\s-]+do[\s-]+not|please[\s-]+don't)[\s-]+(?:{_EN_BLANKET_MUT_VERB_COORD_PAT}(?![a-z0-9_])(?!{_EN_SCOPE_EXCL_AFTER_PAT})|(?:make|perform|apply|introduce|produce|do|create|save|commit)[\s-]+(?:(?!other\b|unrelated\b){_BLANKET_L1_DET_OR_MOD_PAT}[ \t-]+)*{_CHANGE_NOUNS_PAT}(?:[ \t-]+of[ \t-]+any[ \t-]+(?:kind|sort|type|form|nature))?(?:[ \t-]+(?:to|in|into|on|across|within|inside|throughout)[ \t-]+{_EN_BLANKET_PROHIB_OBJ_UNIT_PAT}|(?![ \t-]+(?:to|in|into|on|across|within|inside|throughout)\b))(?![a-z0-9_])(?!{_EN_SCOPE_EXCL_AFTER_PAT}))"
    rf"|(?<![a-z0-9_])refrain[\s-]+from[\s-]+{_EN_BLANKET_MUT_GERUND_COORD_PAT}(?![a-z0-9_])(?!{_EN_SCOPE_EXCL_AFTER_PAT})"
    rf"|(?<![a-z0-9_])without[\s-]+(?:(?:making|performing|applying|introducing|producing|(?!other\b|unrelated\b){_BLANKET_L1_DET_OR_MOD_PAT})[ \t-]+)*(?:modifying|editing|changing|writing|saving|persisting|exporting|flushing|overwriting|updating|mutating|touching|altering|committing|{_CHANGE_NOUNS_PAT}(?:[ \t-]+of[ \t-]+any[ \t-]+(?:kind|sort|type|form|nature))?)(?![a-z0-9_])(?!{_EN_SCOPE_EXCL_AFTER_PAT})"
    rf"|(?<![a-z0-9_])(?:leave|keep)[\s-]+(?:(?:anything|everything)[ \t-]+|(?:(?!other\b|unrelated\b){_BLANKET_L1_DET_OR_MOD_PAT}[ \t-]+)+){_UNCHANGED_STATE_COMP_PAT}(?![a-z0-9_])"
    r"|只读(?!模式|视图|副本|权限|状态|连接|字段|属性|事务|节点|库|表|列|缓存|锁|挂载|文件|目录|配置|接口|路由|开关|标记|标志|用户|角色|令牌)"
    rf"|仅查|只查|仅查看|只查看|仅查询|只查询|只检查|仅检查|仅审查|只审查|仅排查|只排查|仅分析|只分析|仅统计|只统计|仅汇报|只汇报|仅输出|只输出|仅做只读|(?:只做|仅做)(?:检查|审查|审阅|评审|巡检|排查|分析|查询|查看|审计|核查|诊断|统计)|只读不写|只看不改|仅看不改|(?:不修改|不改动|不变更|不更改|不编辑|不覆盖|不重写|不触碰|不更新|不写入|不写回|不保存|不存入|不刷盘|不落盘|不持久化|不导出|(?:不改|不动|不写|不存|不碰)\s*(?:任何|所有|全部|一切|整个|全仓|当前|本地))(?!\s*{_ZH_PROHIBITED_SCOPE_EXCL_PAT})|(?<!如果)(?<!若)(?<!当)(?<!假如)(?<!要是)(?<!一旦)(?:不|未)(?:做|作|作出|进行|产生|提交|执行|有任何)\s*(?:任何|一切|丝毫|额外)?\s*(?:(?:形式|方式|种类|类型|性质)(?:的|上)?\s*)?(?:{_ZH_PROHIBITED_OBJ_NOUN_PAT}(?:的|上的)?)?(?:修改|改动|变更|写入|写回|保存|存入|更新|编辑|删除|移除|提交|刷盘|落盘|持久化|变动)(?!\s*{_ZH_PROHIBITED_SCOPE_EXCL_PAT})|不改代码|不动代码|不改文件|不动文件|不存文件|不写文件|零修改|零改动|无修改|无改动"
    rf"|(?:(?:任何|所有|全部|一切|整个|全仓)(?:的)?\s*(?!{_ZH_PROHIBITED_SCOPE_EXCL_PAT}|测试|单测|用例|现有|原有|原){_ZH_BLANKET_ARTIFACT_HEAD_PAT}(?:\s*(?:和|与|及|或|以及)\s*{_ZH_BLANKET_ARTIFACT_OR_DIR_OBJ_PAT})*\s*(?:均|都|一律|统统|全|全部|全程|一概|绝)?\s*(?:不允许|不准许|不容许|不准|不许|不得|不可|不能|禁止|严禁|不要|切勿|请勿|请不要|无需|无须|不必|不用|别)\s*{_ZH_ANY_MANNER_ADV_PAT}?(?:(?:被|去|再|进行|(?:做|作)(?:出)?|加以|予以)\s*)*(?:任何|一切|丝毫)?\s*{_ZH_CORE_EDIT_COORD_ACTION_PAT})"
    rf"|(?:(?:任何|一切|所有)\s*(?:(?:形式|方式|种类|类型|性质|层面|方面)(?:的|上的)?\s*)?(?:(?!{_ZH_PROHIBITED_SCOPE_EXCL_PAT}|测试|单测|用例){_ZH_PROHIBITED_OBJ_NOUN_PAT}(?:的|上的)?\s*)?(?:(?:形式|方式|种类|类型|性质)(?:的|上的)?\s*)?(?:修改|改动|变更|更改|更动|变动|写入|写回|保存|编辑|覆盖|重写)\s*(?:均|都|一律|统统|一概|绝)?\s*(?:不允许|不准许|不容许|不准|不许|不得|不可|不能|禁止|严禁))"
    rf"|(?:(?:禁止|不要|不得|不许|不准|不允许|不准许|不容许|无需|无须|不必|不用|切勿|请勿|请不要|不可|不能|严禁|勿){_ZH_PROHIBITED_MUT_BODY_PAT})"
    rf"|(?:(?:^|[，,。！？!?\s；;：:（）()\[\]]|(?<=请)|(?<=千万)|(?<=一定)|(?<=暂时)|(?<=先))别{_ZH_PROHIBITED_MUT_BODY_PAT})",
    re.IGNORECASE | re.MULTILINE,
)
_LEGACY_EXTRA_EXCLUDE_RE = re.compile(
    r"(?<![a-z0-9_])(?:inspect|investigate|query|do[\s-]+not|don't|without[\s-]+changing)(?![a-z0-9_])"
    r"|(?:^|[。！？\s])(?:请)?(?:查询|查看)|调查|不修改|禁止|不要|无需|不得|不允许|不许|不准|严禁|切勿|请勿",
    re.IGNORECASE | re.MULTILINE,
)
_EXTENSIONS = {
    ".py": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".sql": "sql",
    ".rs": "rust",
    ".go": "go",
}


def _has_explicit_readonly_directive(
    norm: str,
    *,
    _res_pred_cache: dict[str, set[int]] | None = None,
    _full_context: str | None = None,
) -> bool:
    if not _PROHIB_OR_READONLY_SIGNAL_RE.search(norm):
        return False
    chk = _unwrap_wrapped_prohibitions(norm) if "\n" in norm else norm
    res_pred_ro_starts: set[int] | None = None
    l1_break_starts: list[int] | None = None
    l1_break_ends: list[int] | None = None
    for m in _EXPLICIT_READONLY_DIRECTIVE_RE.finditer(chk):
        m_txt = m.group(0).strip()
        if _BARE_READONLY_TOKEN_RE.fullmatch(m_txt):
            if res_pred_ro_starts is None:
                if _res_pred_cache is not None and chk in _res_pred_cache:
                    res_pred_ro_starts = _res_pred_cache[chk]
                else:
                    res_pred_ro_starts = _collect_readonly_resource_predicate_ro_starts(chk)
                    if _res_pred_cache is not None:
                        _res_pred_cache[chk] = res_pred_ro_starts
            if m.start() in res_pred_ro_starts:
                continue
        if m_txt.startswith("不") and not re.match(r"^不(?:要|得|许|准|可|能)", m_txt):
            if l1_break_ends is None:
                l1_bms = list(_OVERRIDE_SENT_BREAK_RE.finditer(chk))
                l1_break_starts = [bm.start() for bm in l1_bms]
                l1_break_ends = [bm.end() for bm in l1_bms]
            assert l1_break_starts is not None
            b_i1 = bisect.bisect_right(l1_break_ends, m.start())
            sent_s1 = l1_break_ends[b_i1 - 1] if b_i1 > 0 else 0
            sent_e1 = l1_break_starts[b_i1] if b_i1 < len(l1_break_starts) else len(chk)
            if _is_bare_bu_fault_symptom_prefix(chk, sent_s1, m.start()):
                continue
            last_sep_m = None
            for sm1 in _COMMA_LIKE_SEP_RE.finditer(chk, sent_s1, m.start()):
                last_sep_m = sm1
            clause_s1 = last_sep_m.end() if last_sep_m is not None else sent_s1
            full_ctx_l1 = _full_context if _full_context is not None else chk
            if (
                _ZH_BARE_BU_IO_SYMPTOM_VERB_RE.search(chk[m.start() : min(len(chk), m.end() + 8)])
                and not _ZH_EXPLICIT_DIRECTIVE_FRAME_RE.search(chk[clause_s1 : m.end()])
                and not _ZH_READ_INSPECT_CUE_RE.search(full_ctx_l1)
                and _ZH_FAULT_OR_BUG_CONTEXT_CUE_RE.search(full_ctx_l1)
            ):
                continue
        return True
    return False


def normalize_directive_text(text: str) -> str:
    """Normalize NFKC fullwidth forms, Unicode hyphen/dash/apostrophe variants, and whitespace/newline runs."""
    norm = unicodedata.normalize("NFKC", str(text or "")).translate(_UNICODE_PUNCT_MAP)
    if "\r" in norm:
        norm = norm.replace("\r\n", "\n").replace("\r", "\n")
    if _NON_SPACE_HORIZ_WS_RE.search(norm):
        norm = _NON_SPACE_HORIZ_WS_RE.sub(" ", norm)
    if "  " in norm:
        norm = _HORIZ_SPACE_RUN_RE.sub(" ", norm)
    if "\n\n\n" in norm or "\n " in norm:
        norm = _MULTI_BLANK_LINE_RUN_RE.sub("\n\n", norm)
    return norm


_EN_STANDALONE_INTERROGATIVE_PAT = (
    r"(?:"
    r"(?:how|why|whether)(?![a-z0-9_])"
    r"|(?:what|which|who)\s+(?:is|are|was|were|do|does|did|has|have|had|can|could|would|will|should|shall|may|might|to|happened|happens|caused|causes|changed|changes|failed|fails)(?![a-z0-9_])"
    r"|(?:what|which|who|when|where)\b[^\n;]*\?"
    r"|(?:when|where)\s+(?:is|are|was|were|do|does|did|has|have|had|can|could|would|will|should|shall|may|might|to)(?![a-z0-9_])"
    r"|(?:do|does|did|should|can|could|would|will)\s+(?:we|i)(?![a-z0-9_])"
    r"|(?:is|are|was|were|does|did|has|had)\s+(?:it|this|that|these|those|there|they|he|she)(?![a-z0-9_])"
    r"|(?:is|are|was|were|do|does|did|has|have|had|should|can|could|will|would|may|might)\b(?!\s+you\b)[^\n;]*\?"
    r"|(?:(?:do|would)\s+you\s+(?:have\s+|know\s+))?(?:any\s+(?:ideas?|clues?|thoughts?|sense|theories|theory|hunches?|insights?)(?:\s+(?:on|about|into|as\s+to))?\s+(?:why|how|whether|if|what|which|where|when|who)\b[^\n;]*\?)"
    r"|(?:do\s+you\s+know|(?:can|could|would)\s+you\s+(?:explain|tell\s+(?:me|us)|clarify|confirm|walk\s+(?:(?:me|us)\s+)?through|suggest|propose|recommend|outline|advise)|(?:i'm\s+|i\s+am\s+|we're\s+|we\s+are\s+|just\s+)?(?:wondering|curious)(?:\s+about)?)\s+(?:why|how|whether|if|what|which|where|when|who)\b[^\n;]*\?"
    r")"
)
_ZH_INTERROGATIVE_ANYWHERE_PAT = (
    r"(?:如何|怎么|怎样|为什么|为何|是否|是不是|对不对|存不存在|有没有|有无|需不需要|要不要|应不应该|该怎么|该如何|"
    r"(?<!无论)(?<!不管)(?<!不论)(?<!任何)(?<!每当)(?:何时|什么时候|在哪(?:里|儿)?)|"
    r"(?<!无论)(?<!不管)(?<!不论)(?<!任何)(?<!每当)(?<!在)哪(?:里|儿)|"
    r"(?:能不能|可否|能否)(?!\s*(?:帮我|请|麻烦)))"
)
_ZH_DIRECT_WH_CLAUSE_RE = re.compile(
    r"(?:如何|怎么|怎样|为什么|为何|该怎么|该如何|"
    r"(?<!无论)(?<!不管)(?<!不论)(?<!任何)(?<!每当)(?:何时|什么时候|在哪(?:里|儿)?)|"
    r"(?<!无论)(?<!不管)(?<!不论)(?<!任何)(?<!每当)(?<!在)哪(?:里|儿))",
    re.IGNORECASE,
)
_ZH_POLITE_IMPERATIVE_QING_PAT = r"(?<![邀申聘])请(?!问|教|求|示|假)"
_ZH_POLITE_QUERY_LEAD_TOKEN_PAT = (
    rf"(?:{_ZH_POLITE_IMPERATIVE_QING_PAT}|帮(?:我(?:们)?|忙)|给(?:我(?:们)?)|替我(?:们)?|为我(?:们)?|麻烦|烦请|先)"
)
_ZH_ONLY_ADV_PAT = r"(?:只(?:需|需要|要)?|仅(?:需|需要|要)?|光|单纯)"
_ZH_INSPECT_IF_HEAD_RE = re.compile(
    rf"^\s*(?:(?:{_ZH_POLITE_QUERY_LEAD_TOKEN_PAT}|{_ZH_ONLY_ADV_PAT})\s*)*"
    r"(?:检查|查看|查询|排查|调查|考察|探究|探查|摸底|排障|溯源|剖析|审查|审阅|评审|检阅|阅读|读取|查阅|浏览|研读|通读|翻阅|调阅|细读|精读|预览|检索|搜索|查找|读一下|读一读|"
    r"巡检|盘点|摸排|调研|核查|核对|检视|审视|研判|确认|核实|定位|找出|查出|查明|搞清楚|弄清楚|分析|诊断|审计|追踪|观察|看一下|看下|看看)",
    re.IGNORECASE,
)
_ZH_CLAUSE_QUERY_HEAD_PAT = (
    r"(?:"
    rf"(?:{_ZH_ONLY_ADV_PAT}\s*)?"
    r"(?:请问|请教(?:一下)?|查询|查看|检查|检视|审视|研判|排查|调查|考察|探究|探查|摸底|排障|溯源|剖析|审查|审阅|评审|检阅|巡检|盘点|摸排|调研|核查|核对|审计|分析|诊断|统计|列出|列举|展示|显示|说明|解释|"
    r"汇总|总结|对比|比较|阅读|读取|查阅|浏览|研读|通读|翻阅|调阅|细读|精读|预览|检索|搜索|查找|读一下|读一读|获取|观察|汇报|"
    r"回答|解答|告知|告诉(?:我(?:们)?)?|(?:确认|核实|梳理|定位|评估|追踪|复盘|了解)(?:一下)?|"
    rf"(?:做|作|进行|开展)(?:一次|一轮|一个|一份|一下)?\s*{_ZH_REVIEW_QUAL_PAT}{_ZH_REVIEW_NOUN_PAT}|"
    r"搞清楚|弄清楚|查明|找出|查出|讲一下|介绍一下|看一下|看下|看看)"
    r"|(?:只|仅|光)(?:看|查)"
    r")"
)
_EN_ARTIFACT_COMPOUND_TAIL_NOUN_PAT = (
    r"(?:endpoints?|hooks?|handlers?|routes?|routers?|middlewares?|services?|servers?|workers?|daemons?|"
    r"jobs?|tasks?|commands?|clis?|flags?|options?|args?|arguments?|params?|parameters?|fields?|columns?|"
    r"tables?|schemas?|indexes|indices|models?|classes|class|structs?|types?|interfaces?|methods?|functions?|"
    r"fns?|funcs?|helpers?|utils?|utilities|modules?|packages?|libraries|library|scripts?|tools?|bots?|agents?|"
    r"clients?|adapters?|wrappers?|providers?|controllers?|managers?|builders?|factories|factory|parsers?|"
    r"validators?|checkers?|scanners?|runners?|loops?|queues?|buffers?|caches?|stores?|ledgers?|files?|paths?|"
    r"dirs?|directories|configs?|configurations?|settings?|policies|policy|rules?|limits?|thresholds?|timeouts?|"
    r"intervals?|counters?|metrics?|gauges?|headers?|payloads?|bodies|body|responses?|requests?|events?|signals?|"
    r"callbacks?|listeners?|triggers?|buttons?|panels?|views?|pages?|modals?|dialogs?|components?|widgets?|"
    r"badges?|icons?|tabs?|apis?|urls?|uris?|ports?|sockets?|locks?|mutexes|mutex|tokens?|keys?|secrets?|"
    r"certs?|certificates?|tests?|suites?|fixtures?|cases?|gates?|guards?|filters?|stages?|steps?|phases?|"
    r"passes|pass|pipelines?)"
)
_EN_LIGHT_QUERY_HEAD_BOUNDARY_PAT = (
    rf"(?![a-z0-9_-])(?!\s+{_EN_ARTIFACT_COMPOUND_TAIL_NOUN_PAT}\b)"
)
_EN_GIVE_IO_CLAUSE_VERB_GUARD_PAT = (
    r"(?!(?:(?:please|just|quickly|first)\s+)*"
    r"(?:run|do|perform|make|conduct|take|have|get|give|check|inspect|review|audit|verify|test|ensure|confirm)\b)"
)
_EN_GIVE_IO_PREP_CONJ_PAT = (
    r"(?:in|on|at|for|of|from|under|within|into|inside|across|with|by|to|and|or)"
)
_EN_GIVE_IO_NEXT_CHUNK_PAT = (
    r"(?:"
    rf"{_EN_GIVE_IO_PREP_CONJ_PAT}\s+{_EN_GIVE_IO_CLAUSE_VERB_GUARD_PAT}(?:(?:a|an|one|another)\s+)?(?!(?:a|an|one|another)\b)(?![.!?;:。！？\n；])\S+\s+"
    rf"|(?!(?:a|an|one|another)\b)(?![.!?;:。！？\n；])\S+,\s+(?:(?:and|or)\s+)?{_EN_GIVE_IO_CLAUSE_VERB_GUARD_PAT}(?:(?:a|an|one|another)\s+)?(?!(?:a|an|one|another)\b)(?![.!?;:。！？\n；])\S+\s+"
    rf"|(?!(?:a|an|one|another|then|also|{_EN_GIVE_IO_PREP_CONJ_PAT})\b)(?![.!?;:。！？\n；])\S+(?<!,)\s+"
    r")"
)
_EN_LEADING_QUERY_VERBS_PAT = (
    r"(?:inspect|investigate|query|check|review|audit|analyze|analyse|diagnose|list|show|display|print|"
    r"summarize|summarise|explain|describe|report|read|view|get|count|compare|diff|find(?:\s+out)?|locate|"
    r"search|trace|observe|monitor|track|watch|clarify|confirm|understand|determine|identify|explore|examine|assess|evaluate|"
    r"walk\s+(?:(?:me|us)\s+)?through|look\s+(?:at|into|over|through)|"
    rf"(?:take|have|get|give)\s+(?:(?:a|an|one|another)\s+)?(?:(?!(?:look|peek|glance|gander)\b)[a-z]+(?:[\s,]+|-)){{0,2}}(?:look|peek|glance|gander){_EN_LIGHT_QUERY_HEAD_BOUNDARY_PAT}(?:\s+(?:at|into|over|through|on|in))?|"
    rf"give\s+(?:(?:a|an|one|another)\s+)?(?!(?:a|an|one|another)\b)(?![.!?;:。！？\n；])\S+\s+{_EN_GIVE_IO_NEXT_CHUNK_PAT}{{0,15}}(?:a|an|one|another)\s+(?:(?!(?:look|peek|glance|gander|check|review|read|scan|audit|inspection|once-over)\b)[a-z]+(?:[\s,]+|-)){{0,2}}(?:look|peek|glance|gander|check|review|read|scan|audit|inspection|once-over){_EN_LIGHT_QUERY_HEAD_BOUNDARY_PAT}|"
    rf"(?:run|do|perform|make|conduct)\s+(?:(?:a|an|one|another)\s+)?(?:(?:read[\s-]?only|[a-z]+)[\s-]+){{0,2}}(?:check|inspection|audit|review|analysis|diagnosis|scan|query|walkthrough){_EN_LIGHT_QUERY_HEAD_BOUNDARY_PAT}|"
    rf"(?:give|provide|share|offer)(?:\s+(?:me|us))?\s+(?:(?:a|an|one|the|your|some|brief|short|quick|clear|concise|high[\s-]level|detailed|full|read[\s-]?only|static)\s+){{0,3}}(?:explanation|summary|overview|walkthrough|breakdown|rundown|analysis|diagnosis|assessment|evaluation|review|audit|inspection){_EN_LIGHT_QUERY_HEAD_BOUNDARY_PAT}|"
    rf"(?:i|we)\s+(?:(?:only|just|simply|merely)\s+)?(?:need|want|would\s+like|(?:am|'m|are|'re)\s+looking\s+for)\s+(?:to\s+(?:understand|know|see|check|inspect|review|verify|confirm|clarify|find\s+out|figure\s+out)\b|(?:(?:a|an|one|the|some|your)\s+)?(?:(?:brief|short|quick|clear|concise|high[\s-]level|detailed|full|read[\s-]?only|static)\s+){{0,2}}(?:explanation|summary|overview|walkthrough|breakdown|rundown|analysis|diagnosis|assessment|evaluation|review|audit|inspection){_EN_LIGHT_QUERY_HEAD_BOUNDARY_PAT})|"
    r"(?:suggest|propose|recommend|outline|advise)(?=\s+(?:how|why|whether|what|which|(?:(?:a|an|one|two|three|some|any|the|this|these|your|our|possible|potential|alternative|minimal|safe|safer|candidate|needed|necessary|recommended|proposed|code|file|source|config|configuration|schema|small|minor|clean|cleaner|simple|simpler|better|best|proper|targeted|scoped|surgical|concrete|specific|appropriate|suitable|viable|quick|short|brief|detailed|follow[\s-]up)\s+){0,4}(?:fix(?:es)?|patch(?:es)?|changes?|edits?|modifications?|updates?|remed(?:y|ies)|remediations?|solutions?|improvements?|workarounds?|approaches?|options?|steps?|ways?|plans?|strategies|strategy|diffs?|refactors?|refactoring))\b)|"
    r"figure\s+out|tell\s+(?:me|us)|let\s+(?:me|us)\s+know)"
)
_ZH_EXPORT_PREP_PAT = r"(?:到(?!(?:期|达|来|手|账|位))|至|为|成)"
_ZH_EXPORT_OBJ_SPAN_PAT = (
    r"(?:(?!(?:并(?:且)?|同时|然后|接着|随后))[^，,；;。！？!?\n]){1,40}?"
)
_ZH_EXPORT_MUT_PAT = (
    rf"(?:导出{_ZH_EXPORT_PREP_PAT}(?!了)"
    rf"|导出\s*{_ZH_EXPORT_OBJ_SPAN_PAT}{_ZH_EXPORT_PREP_PAT}(?!了)(?=\s*\S))"
)
_ZH_MUT_VERBS_GROUP_PAT = (
    rf"(?:修改|改动|变更|更新|提交|修复|写入|写回|写到|写进|写至|保存|存入|存到|存进|存至|刷盘|落盘|{_ZH_EXPORT_MUT_PAT}|"
    r"清理|清空|删除|移除|新增|添加|创建|实现|重构|补齐|回填|迁移|订正|纠正|重写|覆盖|持久化|恢复)"
)
_ZH_POLITE_INSPECT_STEP_PAT = (
    r"(?:先\s*)?(?:检查|查看|查询|排查|审查|审阅|评审|检阅|巡检|盘点|摸排|调研|核查|核对|检视|确认|核实|定位|找出|查出|查明|分析|诊断|审计|追踪|观察|"
    r"阅读|读取|查阅|浏览|研读|通读|翻阅|调阅|细读|精读|预览|检索|搜索|查找|读一下|读一读|"
    r"输出|打印|导出|备份|收集|获取|(?:只|仅|光)?(?:看一下|看下|看看))"
)
_ZH_STRICT_IMP_ADV_PAT = (
    r"(?:先|顺便|直接|再|及时|立即|马上|重新|再次|彻底|完全|一并|统一|手动|强制|全量|增量|批量|快|赶紧|尽快)"
)
_ZH_IMPERATIVE_ADV_PAT = (
    r"(?:先|顺便|直接|再|及时|立即|马上|重新|再次|彻底|完全|一并|统一|自动|手动|强制|同步|异步|全量|增量|批量|快|赶紧|尽快)"
)
_ZH_GUO_COMPOUND_SUFFIX_PAT = (
    r"(?:期|程|滤|度|载|时|早|晚|多|少|长|短|大|小|高|低|快|慢|旧|老|去|后|于|"
    r"账|渡|剩|桥|户|境|夜|关|半|线|界|限|量|热|频|密|宽|严|松|深|浅|细|粗|敏|失|错|激|分|火|头|重|轻|久|远|近|紧|满|饱|冷|暖|硬|软|亮|暗)"
)
_ZH_PERFECTIVE_ASP_PAT = (
    rf"(?:(?:到|至|入|进|在|成|为|回|完|好|上|掉|走)了|了|过(?!{_ZH_GUO_COMPOUND_SUFFIX_PAT}))"
)
_ZH_WRITABLE_ARTIFACT_SUFFIX_PAT = (
    r"(?:配置|文件|数据|记录|日志|代码|规则|策略|白名单|黑名单|目录|表|字段|索引|队列|回执|快照|备份|版本|参数|阈值|权限|令牌|密钥|证书)"
)
_ZH_RESULTATIVE_COMPLEMENT_ONLY_PAT = (
    r"(?:"
    rf"(?<=恢复)(?:(?:到|为|成|至)\s*)?正常(?![^\s，,；;。！？!?]{{0,6}}{_ZH_WRITABLE_ARTIFACT_SUFFIX_PAT})[^\s，,；;。！？!?]{{0,8}}"
    r"|(?:(?:到|为|成|至)\s*)?(?:"
    r"正常(?:状态|运行|工作)?"
    r"|成功|完成|完毕|生效|一致|就绪|可用|在线|健康|稳定"
    r"|可用状态|健康状态|就绪状态|在线状态|一致状态|稳定状态"
    r"|到位|妥当|结束|好|完|通|上|住|掉"
    r"|失败|异常|出错|报错|超时|中断|卡住|挂掉)"
    r")(?:了)?"
)
_ZH_STORAGE_PREP_DEST_PAT = (
    r"(?:(?:写入|保存|存入|写回|刷盘|落盘|持久化|提交|同步|恢复|回退|迁移)(?:到(?!(?:期|达|来|手|账|位))|至)"
    r"|(?:写|存|刷|导出)(?:到(?!(?:期|达|来|手|账|位))|进|至|为|成))\s*(?:__path_token__\s*|[^\s，,。！？!?；;与和及/\\的]+)"
)
_ZH_POLITE_MODAL_PAT = (
    r"(?:能不能|可不可以|可否|能否|是否可以|是否能够|是否能|是不是可以|是不是能够|是不是能|可以|能够|方便)"
)
_ZH_POLITE_REQ_PAT = (
    r"(?:"
    rf"{_ZH_POLITE_IMPERATIVE_QING_PAT}|帮我|帮忙|麻烦|烦请|(?:好|行)吗"
    rf"|{_ZH_POLITE_MODAL_PAT}\s*(?:帮我|帮忙|{_ZH_POLITE_IMPERATIVE_QING_PAT}|麻烦|烦请)"
    rf"|(?:^|[，,；;。！？!?\n])\s*(?:(?:请问|请教(?:一下)?)\s*)?(?:(?:你|您)\s*)?{_ZH_POLITE_MODAL_PAT}\s*"
    rf"(?:"
    rf"(?:{_ZH_STRICT_IMP_ADV_PAT}\s*)*(?:{_ZH_MUT_VERBS_GROUP_PAT}|(?:把|将|给)\S)"
    rf"|(?:{_ZH_IMPERATIVE_ADV_PAT}\s*)+(?!{_ZH_STORAGE_PREP_DEST_PAT}){_ZH_MUT_VERBS_GROUP_PAT}(?!{_ZH_PERFECTIVE_ASP_PAT}|{_ZH_RESULTATIVE_COMPLEMENT_ONLY_PAT}\s*(?:[?？]|$)|(?:并(?:且)?|同时)\s*{_ZH_MUT_VERBS_GROUP_PAT}\s*(?:吗|呢|是吧)?\s*(?:[?？]|$))\S+"
    rf"|{_ZH_POLITE_INSPECT_STEP_PAT}[^\n，,；;?？]{{0,32}}?(?:并(?:且)?|同时|然后|再(?:去)?|接着|随后|后)\s*"
    rf"(?:{_ZH_IMPERATIVE_ADV_PAT}\s*)*(?:{_ZH_MUT_VERBS_GROUP_PAT}|(?:把|将|给)\S)"
    rf")"
    rf"|{_ZH_MUT_VERBS_GROUP_PAT}[^\n；;?？]{{0,24}}(?:可以|行|好)吗\s*(?=[?？]|$)"
    r")"
)
_ZH_POLITE_REQ_RE = re.compile(_ZH_POLITE_REQ_PAT, re.IGNORECASE)
_ZH_LEADING_POLITE_MODAL_PREFIX_RE = re.compile(
    rf"^\s*(?:(?:请问|请教(?:一下)?)\s*)?(?:(?:你|您)\s*)?{_ZH_POLITE_MODAL_PAT}\s*",
    re.IGNORECASE,
)
_ZH_READONLY_MODE_LEAD_QUAL_PAT = (
    r"(?:(?:在|以|用|按|按照|遵照|遵循|采用|使用|保持|处于|开启|启用|进入|全程|仅|只|仅限|只限|限于|仅以|只以|仅在|只在|仅用|只用)\s*)?"
    r"只读模式(?:时|下|中)?"
)
_EN_READONLY_MODE_LEAD_QUAL_PAT = (
    r"(?:(?:(?:run|execute|operate|work|stay|keep|remain)\s+)?(?:in|under|using|use|with|via)\s+|"
    r"(?:switch|enter|go|move|transition)\s+(?:to|into)\s+|enter\s+|"
    r"(?:only|strictly|exclusively)\s+(?:in\s+)?)?"
    r"(?:read[\s-]?only|readonly)\s+mode"
)
_EN_PRE_QUERY_NON_LY_ADV_PAT = (
    r"(?:please|just|first|again|now|also|then|still|today|here|already|always|otherwise|else(?!\s+if\b)|"
    r"right\s+now|once\s+again|once\s+more|at\s+first|for\s+now)"
)
_EN_PRE_QUERY_ADV_TOKEN_PAT = (
    rf"(?:{_EN_PRE_QUERY_NON_LY_ADV_PAT}|[a-z]{{2,}}ly)"
)
_EN_PRE_QUERY_COORD_TARGET_PAT = (
    r"(?:[a-z]{2,}ly|then|also|again|now|still|first|right\s+now|once\s+(?:again|more))\b"
)
_EN_PRE_QUERY_ADV_STEP_PAT = (
    rf"(?:{_EN_PRE_QUERY_NON_LY_ADV_PAT}(?:,\s*|\s+)"
    rf"|[a-z]{{2,}}ly(?:,\s*|\s+)(?:(?:and|or)\s+(?={_EN_PRE_QUERY_COORD_TARGET_PAT}))?)"
)
_LEADING_QUERY_DIRECTIVE_RE = re.compile(
    rf"^\s*(?:[(\[【（]?\s*(?:(?:{_ZH_POLITE_QUERY_LEAD_TOKEN_PAT}|务必|严格)\s*|(?:please|kindly|strictly|only|just)(?:,\s*|\s+))*"
    rf"(?:{_ZH_READONLY_MODE_LEAD_QUAL_PAT}|{_EN_READONLY_MODE_LEAD_QUAL_PAT})\s*(?:[，,：:;；—\-\]】）)]+\s*|\s+(?:and|to)\s+|\s*))?(?:"
    rf"(?:(?:{_ZH_POLITE_QUERY_LEAD_TOKEN_PAT}\s*)+|(?:{_EN_PRE_QUERY_ADV_STEP_PAT}){{0,10}}(?:(?:can|could|would|will)\s+you\s+(?:{_EN_PRE_QUERY_ADV_STEP_PAT}){{0,6}})?)?(?:"
    rf"{_ZH_CLAUSE_QUERY_HEAD_PAT}"
    rf"|{_EN_LEADING_QUERY_VERBS_PAT}(?![a-z0-9_]|-[a-z0-9]|\s+only\s+{_EN_READONLY_FEATURE_NOUN_PAT}\b)"
    r")"
    r"|(?:如何|怎么|怎样|为什么|为何|是否|是不是|对不对|存不存在|有没有|有无|要不要|需不需要|应不应该|该怎么|该如何|什么|哪些|哪里|哪儿|谁|何时|(?:能不能|可否|能否)(?!\s*(?:帮我|帮忙|请|麻烦|烦请)))"
    rf"|{_EN_STANDALONE_INTERROGATIVE_PAT}"
    r")"
    rf"|(?:[.!?。！？\n；;])\s*(?:{_EN_PRE_QUERY_ADV_STEP_PAT}){{1,10}}"
    rf"{_EN_LEADING_QUERY_VERBS_PAT}(?![a-z0-9_]|-[a-z0-9]|\s+only\s+{_EN_READONLY_FEATURE_NOUN_PAT}\b)"
    rf"|{_ZH_INTERROGATIVE_ANYWHERE_PAT}"
    rf"|(?:^|[。！？!?\n；;])\s*(?![^\n。！？!?\;；]*{_ZH_POLITE_REQ_PAT})[^\n。！？!?\;；]+(?:吗|呢|是吧|什么|哪些|哪个|谁|多少)\s*[?？]",
    re.IGNORECASE,
)
_ZH_CONJ_SPLIT_RE = re.compile(
    rf"(?:并(?:且)?|(?<![而并尚暂姑权苟])且|而(?:是|只|仅)|"
    rf"(?<![然因从进反幸偶忽已不得])而(?=\s*(?:(?:{_ZH_POLITE_IMPERATIVE_QING_PAT}|帮我|麻烦|烦请|只|仅|就|{_ZH_IMPERATIVE_ADV_PAT})\s*)*{_ZH_MUT_VERBS_GROUP_PAT})|"
    r"同时|然后|再(?:去)?|接着|随后)"
)
_ZH_SEQ_SPLIT_RE = re.compile(
    rf"(?:然后|接着|随后|再去|"
    rf"(?:之后|以后|(?<![然随前先背])后|以便|(?<![可加予难足何无所])以|(?<![原出本向将未由看起过进近用拿])来)"
    rf"(?=\s*(?:(?:{_ZH_POLITE_IMPERATIVE_QING_PAT}|帮我|麻烦|烦请|就|{_ZH_IMPERATIVE_ADV_PAT})\s*)*{_ZH_MUT_VERBS_GROUP_PAT}))"
)
_ZH_UNCONDITIONAL_LEADING_Q_RE = re.compile(
    r"^\s*(?:如何|怎么|怎样|为什么|为何|是否|有没有|有无|需不需要|要不要|应不应该|该怎么|该如何|(?:能不能|可否|能否)(?!\s*(?:帮我|请|麻烦)))",
    re.IGNORECASE,
)
_ZH_QUESTION_MARKED_LEADING_Q_RE = re.compile(
    r"^\s*(?:什么|哪些|哪里|哪儿|谁|何时)",
    re.IGNORECASE,
)
_ZH_EXPLANATORY_COMPLEMENT_RE = re.compile(
    rf"^\s*(?:{_ZH_POLITE_QUERY_LEAD_TOKEN_PAT}\s*)*(?:说明|解释|介绍|阐述|总结|汇总|描述)\s*(?:一下)?\s*"
    r"[^\n，,；;]{0,20}?(?:如何|怎么|怎样|为什么|为何|是否|有没有|有无|需不需要|要不要|应不应该|该怎么|该如何|何时|什么时候|在哪(?:里|儿)?)",
    re.IGNORECASE,
)
_ZH_INTERROGATIVE_CLAUSE_MARKER_RE = re.compile(
    _ZH_INTERROGATIVE_ANYWHERE_PAT,
    re.IGNORECASE,
)
_ZH_LEADING_CLAUSE_QUERY_RE = re.compile(
    rf"^\s*(?:{_ZH_POLITE_QUERY_LEAD_TOKEN_PAT}\s*)*{_ZH_CLAUSE_QUERY_HEAD_PAT}",
    re.IGNORECASE,
)
_ZH_ONLY_LOOK_HEAD_RE = re.compile(
    rf"^\s*(?:{_ZH_POLITE_QUERY_LEAD_TOKEN_PAT}\s*)*{_ZH_ONLY_ADV_PAT}\s*"
    r"(?:看一下|看下|看看|看|查看|查询|检查|排查|定位|分析|诊断|审查|审阅|阅读|读取|查阅|浏览|研读|通读|翻阅|调阅|细读|精读|预览|检索|搜索|查找|读一下|读一读|"
    r"汇总|总结|列出|列举|展示|显示|说明|解释|核查|核对|确认|核实|梳理|追踪|复盘)",
    re.IGNORECASE,
)
_ZH_EVENT_TAIL_RE = re.compile(
    r"(?:重启|重连|启动|冷启动|热启动|崩溃|闪退|宕机|挂掉|卡死|死锁|断网|断连|断电|掉电|停电|停机|"
    r"离线|失联|超时|失败|故障|报错|错误|异常|中断|抢占|取消|撤销|过期|失效|抖动|限流|熔断|降级|"
    r"重试|重放|回滚|回退|升级|迁移|扩容|缩容|发版|发布|部署|切换|主备切换|提交|写入|落盘|初始化|"
    r"退出|终止|停止|杀进程|被杀|强杀|重启服务|恢复连接|网络恢复|"
    r"(?<![A-Za-z0-9_])(?:oom|crash|panic|kill|sigkill|sigterm|timeout|restart|reboot|reconnect|failover|rollback)(?![A-Za-z0-9_]))\s*$",
    re.IGNORECASE,
)
_ZH_RUNTIME_BEHAVIOR_MOD_PAT = (
    r"(?:(?:自动|手动|异步|同步|增量|全量|批量|定时|实时|延迟|幂等|原子|安全|静默|强制|直接|立即|马上|及时|重新|再次|后台|离线|在线|本地|远端|远程|并发|串行)\s*){0,4}+"
)
_ZH_RUNTIME_BEHAVIOR_VERB_CORE_PAT = (
    rf"(?:持久化|恢复|落盘|写入|写回|写到|写进|写至|保存|存入|存到|存进|存至|刷盘|{_ZH_EXPORT_MUT_PAT}|导出|更新|变更|清理|清空|回填|迁移|提交|覆盖|实现|删除|移除|新增|添加|创建)"
)
_ZH_NP_COORD_CONJ_PAT = r"(?:以及其|及其|与其|和其|以及|与|和|及|或|同|跟|/|、)"
_ZH_NP_DEFECT_ADJ_ONLY_PAT = (
    r"(?:所有|全部|一切|任何|这些|那些|该|此|各|已经|已|曾经|曾|完全|彻底|疑似|可能|暂时|临时|老旧|陈旧|历史)*"
    r"(?:过期|过时|过早|过旧|过长|过大|过多|错误|失效|无效|残留|缺失|损坏|破损|异常|多余|冗余|废弃|作废|脏|旧|老|坏|"
    r"重复|冲突|不一致|不合法|非法|孤立|悬空|滞留|超时|出错|故障|违规|越界|"
    r"之前|以前|先前|早先|刚才|此前|上次|前次|往期|早期|前期|后期|近期|最近|"
    r"临时|暂存|遗留|未用|闲置|空余|静态|动态|本地|远端|远程|外部|内部|自定义|内置|手工|手动|自动|待发|待办|待处理|未完成|已关闭|已取消|"
    r"原有|默认|现有|当前|目前|最新|最终|全部|所有|一切|任何|整个|全局|局部|上述|以上|指定|对应|相关|旧有|既有|固有)"
)
_ZH_NP_SHORT_OBJ_PAT = (
    rf"(?!{_ZH_NP_DEFECT_ADJ_ONLY_PAT}(?:的|{_ZH_NP_COORD_CONJ_PAT}))"
    r"(?:(?!(?:并(?:且)?|同时|然后|再(?:去)?|接着|随后|以及其|及其|与其|和其|以及))[^\s，,。！？!?；;与和及或同跟/、的]){1,12}"
)
_ZH_NP_COORD_OBJ_PAT = (
    rf"{_ZH_NP_SHORT_OBJ_PAT}(?:\s*{_ZH_NP_COORD_CONJ_PAT}\s*{_ZH_NP_SHORT_OBJ_PAT}){{0,3}}"
)
_ZH_META_NOUN_ATTR_MOD_PAT = (
    r"(?:(?:具体|详细|完整|整体|全局|局部|全部|所有|核心|关键|主要|基本|底层|上层|内部|外部|"
    r"当前|目前|现有|原有|最新|最终|实际|真实|准确|精确|正常|异常|默认|兜底|回退|边缘|极端|特殊|一般|常见|典型|根本|直接|间接|"
    r"先后|前后|上下|左右|内外|快慢|高低|大小|多少|长短|早晚|新旧|好坏|正反|主次|轻重|缓急|"
    r"执行|运行|工作|处理|流转|调度|调用|触发|判定|校验|检查|计算|路由|分发|投递|消费|生产|读写|输入|输出|加载|解析|序列化|"
    r"业务|系统|模块|服务|接口|代码|数据|缓存|队列|事务|并发|异步|同步)(?:的)?){0,3}"
)
_ZH_PURE_PROCESS_META_NOUN_PAT = (
    r"(?:逻辑|流程|机制|原理|路径|链路|过程|方式|方法|模式|结构|设计|行为|表现|原因|时间|次数|位置|格式|地址|"
    r"时机|顺序|次序|先后|阶段|步骤|环节|条件|前提|判定|语义|含义|作用|影响|效果|开销|耗时|延迟|频率|"
    r"概率|比例|阈值|边界|范围|约束|限制|契约|规范|定义|调用链|上下文|生命周期|状态机|因果|关系|区别|异同)"
)
_ZH_RUNTIME_BEHAVIOR_HEAD_NOUN_PAT = (
    rf"(?:{_ZH_PURE_PROCESS_META_NOUN_PAT}|策略|规则|"
    r"记录|历史|日志|情况|状态|列表|详情|摘要|数量|信息|结果|对比|差异|内容|"
    r"回归|风险|隐患|缺陷|故障|异常|漏洞|瓶颈|性能|影响面|覆盖率|兼容性|一致性|幂等性|安全性|稳定性|可靠性)"
)
_ZH_RUNTIME_BEHAVIOR_HEAD_SEQ_PAT = (
    rf"{_ZH_RUNTIME_BEHAVIOR_HEAD_NOUN_PAT}(?:\s*{_ZH_NP_COORD_CONJ_PAT}\s*{_ZH_RUNTIME_BEHAVIOR_HEAD_NOUN_PAT}){{0,3}}"
)
_ZH_MOD_RUNTIME_BEHAVIOR_HEAD_UNIT_PAT = rf"{_ZH_META_NOUN_ATTR_MOD_PAT}{_ZH_RUNTIME_BEHAVIOR_HEAD_NOUN_PAT}"
_ZH_MOD_RUNTIME_BEHAVIOR_HEAD_SEQ_PAT = (
    rf"{_ZH_MOD_RUNTIME_BEHAVIOR_HEAD_UNIT_PAT}(?:\s*{_ZH_NP_COORD_CONJ_PAT}\s*{_ZH_MOD_RUNTIME_BEHAVIOR_HEAD_UNIT_PAT}){{0,3}}"
)
_ZH_MOD_PURE_PROCESS_META_UNIT_PAT = rf"{_ZH_META_NOUN_ATTR_MOD_PAT}{_ZH_PURE_PROCESS_META_NOUN_PAT}"
_ZH_MOD_PURE_PROCESS_META_SEQ_PAT = (
    rf"{_ZH_MOD_PURE_PROCESS_META_UNIT_PAT}(?:\s*{_ZH_NP_COORD_CONJ_PAT}\s*{_ZH_MOD_PURE_PROCESS_META_UNIT_PAT}){{0,3}}"
)
_ZH_QUERY_ALL_HEAD_UNIT_PAT = rf"(?:{_ZH_RUNTIME_BEHAVIOR_HEAD_NOUN_PAT}|方案|建议|思路)"
_ZH_QUERY_ALL_HEAD_SEQ_PAT = (
    rf"{_ZH_QUERY_ALL_HEAD_UNIT_PAT}(?:\s*{_ZH_NP_COORD_CONJ_PAT}\s*{_ZH_QUERY_ALL_HEAD_UNIT_PAT}){{0,3}}"
)
_ZH_MOD_QUERY_PURE_META_UNIT_PAT = rf"{_ZH_META_NOUN_ATTR_MOD_PAT}(?:{_ZH_PURE_PROCESS_META_NOUN_PAT}|方案|建议|思路)"
_ZH_MOD_QUERY_PURE_META_SEQ_PAT = (
    rf"{_ZH_MOD_QUERY_PURE_META_UNIT_PAT}(?:\s*{_ZH_NP_COORD_CONJ_PAT}\s*{_ZH_MOD_QUERY_PURE_META_UNIT_PAT}){{0,3}}"
)
_ZH_MOD_QUERY_ALL_HEAD_UNIT_PAT = rf"{_ZH_META_NOUN_ATTR_MOD_PAT}(?:{_ZH_RUNTIME_BEHAVIOR_HEAD_NOUN_PAT}|方案|建议|思路)"
_ZH_MOD_QUERY_ALL_HEAD_SEQ_PAT = (
    rf"{_ZH_MOD_QUERY_ALL_HEAD_UNIT_PAT}(?:\s*{_ZH_NP_COORD_CONJ_PAT}\s*{_ZH_MOD_QUERY_ALL_HEAD_UNIT_PAT}){{0,3}}"
)
_ZH_NP_COORD_OBJ_NO_CORE_VP_PAT = (
    rf"{_ZH_NP_SHORT_OBJ_PAT}"
    rf"(?:\s*{_ZH_NP_COORD_CONJ_PAT}\s*(?!{_ZH_RUNTIME_BEHAVIOR_MOD_PAT}{_ZH_RUNTIME_BEHAVIOR_VERB_CORE_PAT}){_ZH_NP_SHORT_OBJ_PAT}){{0,3}}"
)
_ZH_NP_COORD_OBJ_NO_MUT_VP_PAT = (
    rf"{_ZH_NP_SHORT_OBJ_PAT}"
    rf"(?:\s*{_ZH_NP_COORD_CONJ_PAT}\s*(?!{_ZH_RUNTIME_BEHAVIOR_MOD_PAT}{_ZH_MUT_VERBS_GROUP_PAT}){_ZH_NP_SHORT_OBJ_PAT}){{0,3}}"
)
_ZH_RUNTIME_BEHAVIOR_NP_UNIT_PAT = (
    r"(?:"
    rf"(?>{_ZH_RUNTIME_BEHAVIOR_MOD_PAT})"
    r"(?:持久化|恢复|落盘|写入|写回|保存|存入|刷盘|更新|变更|清理|清空|回填|迁移|提交|覆盖|实现)"
    rf"(?:{_ZH_NP_COORD_CONJ_PAT}(?>{_ZH_RUNTIME_BEHAVIOR_MOD_PAT})(?:持久化|恢复|落盘|写入|写回|保存|存入|刷盘|更新|变更|清理|清空|回填|迁移|提交|覆盖|实现)){{0,8}}+"
    rf"(?:(?:之后|以后|后)?的{_ZH_MOD_RUNTIME_BEHAVIOR_HEAD_SEQ_PAT}|{_ZH_RUNTIME_BEHAVIOR_HEAD_SEQ_PAT})(?!\.[A-Za-z])"
    r"|"
    rf"(?>{_ZH_RUNTIME_BEHAVIOR_MOD_PAT}{_ZH_RUNTIME_BEHAVIOR_VERB_CORE_PAT})(?>{_ZH_NP_COORD_OBJ_NO_CORE_VP_PAT})"
    rf"(?:{_ZH_NP_COORD_CONJ_PAT}(?>{_ZH_RUNTIME_BEHAVIOR_MOD_PAT}{_ZH_RUNTIME_BEHAVIOR_VERB_CORE_PAT})(?>{_ZH_NP_COORD_OBJ_NO_CORE_VP_PAT})?){{0,8}}+"
    r"(?:之后|以后|后)?的"
    rf"{_ZH_MOD_PURE_PROCESS_META_SEQ_PAT}(?!\.[A-Za-z])"
    r")"
)
_ZH_INSPECT_TOPIC_TAIL_NOUN_PAT = (
    r"(?:排查|调查|考察|探究|探查|摸底|排障|溯源|剖析|研判|审视|检查|查看|查询|分析|诊断|审查|审阅|评审|巡检|核查|核对|梳理|调研|复盘|定位|追踪|评估|观测|观察)"
)
_ZH_INSPECT_TOPIC_ASPECT_QUAL_PAT = (
    r"(?:(?:的)?(?:回归|风险|隐患|问题|缺陷|故障|异常|漏洞|瓶颈|性能|影响|影响面|覆盖率|兼容性|一致性|幂等性|安全性|稳定性|可靠性)){0,3}"
)
_ZH_RUNTIME_BEHAVIOR_NP_RE = re.compile(
    rf"^\s*(?:(?:此次|本次|这次|该|此|当前|目前|现有|线上|本地)(?:的)?\s*)?"
    rf"{_ZH_RUNTIME_BEHAVIOR_NP_UNIT_PAT}(?:\s*{_ZH_NP_COORD_CONJ_PAT}\s*{_ZH_RUNTIME_BEHAVIOR_NP_UNIT_PAT}){{0,4}}"
    rf"(?:{_ZH_INSPECT_TOPIC_ASPECT_QUAL_PAT}(?:的)?{_ZH_INSPECT_TOPIC_TAIL_NOUN_PAT})?\s*$",
    re.IGNORECASE,
)
_ZH_RUNTIME_INSPECT_TOPIC_NP_RE = re.compile(
    rf"^\s*(?:(?:此次|本次|这次|该|此|当前|目前|现有|线上|本地)(?:的)?\s*)?"
    rf"{_ZH_RUNTIME_BEHAVIOR_NP_UNIT_PAT}(?:\s*{_ZH_NP_COORD_CONJ_PAT}\s*{_ZH_RUNTIME_BEHAVIOR_NP_UNIT_PAT}){{0,4}}"
    rf"{_ZH_INSPECT_TOPIC_ASPECT_QUAL_PAT}(?:的)?{_ZH_INSPECT_TOPIC_TAIL_NOUN_PAT}\s*$",
    re.IGNORECASE,
)
_ZH_DEST_TOKEN_PAT = r"(?:\s*__path_token__\s*|[^\s，,。！？!?；;与和及/\\的]{1,16})"
_ZH_HAS_MODIFIED_NP_CORE_VERB_RE = re.compile(
    r"(?:修改|改动|变更|更新|提交|修复|写入|写回|写到|写进|写至|写|保存|存入|存到|存进|存至|存|刷盘|落盘|刷|清理|清空|删除|移除|新增|添加|创建|实现|重构|补齐|回填|迁移|订正|纠正|重写|覆盖|持久化|恢复|导出|同步|回退)"
)
_ZH_QUERY_OBJECT_BARE_VERB_NP_RE = re.compile(
    rf"(?>{_ZH_RUNTIME_BEHAVIOR_MOD_PAT})(?:修改|改动|变更|更新|提交|修复|写入|写回|保存|存入|刷盘|落盘|清理|清空|删除|移除|新增|添加|创建|实现|重构|补齐|回填|迁移|订正|纠正|重写|覆盖|持久化|恢复)"
    rf"(?:{_ZH_NP_COORD_CONJ_PAT}(?>{_ZH_RUNTIME_BEHAVIOR_MOD_PAT})(?:修改|改动|变更|更新|提交|修复|写入|写回|保存|存入|刷盘|落盘|清理|清空|删除|移除|新增|添加|创建|实现|重构|补齐|回填|迁移|订正|纠正|重写|覆盖|持久化|恢复)){{0,4}}+"
    rf"{_ZH_QUERY_ALL_HEAD_SEQ_PAT}(?!\.[A-Za-z])",
    re.IGNORECASE,
)
_ZH_QUERY_OBJECT_MODIFIED_NP_RE = re.compile(
    r"(?:"
    rf"(?>{_ZH_RUNTIME_BEHAVIOR_MOD_PAT})(?:修改|改动|变更|更新|提交|修复|写入|写回|保存|存入|刷盘|落盘|清理|清空|删除|移除|新增|添加|创建|实现|重构|补齐|回填|迁移|订正|纠正|重写|覆盖|持久化|恢复)(?:{_ZH_NP_COORD_CONJ_PAT}(?>{_ZH_RUNTIME_BEHAVIOR_MOD_PAT})(?:修改|改动|变更|更新|提交|修复|写入|写回|保存|存入|刷盘|落盘|清理|清空|删除|移除|新增|添加|创建|实现|重构|补齐|回填|迁移|订正|纠正|重写|覆盖|持久化|恢复)){{0,4}}+"
    rf"(?:(?:之后|以后|后)?的{_ZH_MOD_QUERY_ALL_HEAD_SEQ_PAT}|{_ZH_QUERY_ALL_HEAD_SEQ_PAT})(?!\.[A-Za-z])"
    r"|"
    rf"(?>{_ZH_RUNTIME_BEHAVIOR_MOD_PAT}{_ZH_MUT_VERBS_GROUP_PAT})(?>{_ZH_NP_COORD_OBJ_NO_MUT_VP_PAT})"
    rf"(?:{_ZH_NP_COORD_CONJ_PAT}(?>{_ZH_RUNTIME_BEHAVIOR_MOD_PAT}{_ZH_MUT_VERBS_GROUP_PAT})(?>{_ZH_NP_COORD_OBJ_NO_MUT_VP_PAT})?){{0,4}}+"
    r"(?:之后|以后|后)?的"
    rf"{_ZH_MOD_QUERY_PURE_META_SEQ_PAT}(?!\.[A-Za-z])"
    r"|"
    rf"(?>{_ZH_RUNTIME_BEHAVIOR_MOD_PAT})(?:{_ZH_STORAGE_PREP_DEST_PAT}|{_ZH_EXPORT_MUT_PAT}{_ZH_DEST_TOKEN_PAT})"
    r"(?:之后|以后|后)?的"
    rf"{_ZH_MOD_QUERY_ALL_HEAD_SEQ_PAT}(?!\.[A-Za-z])"
    r")",
    re.IGNORECASE,
)
_ZH_CHANGE_NOUN_PHRASE_RE = re.compile(
    r"的(?:修改|改动|变更|更新|提交|修复|写入|写回|保存|存入|刷盘|落盘|持久化|导出|清理|清空|移除|删除|恢复|回归)(?:记录|历史|日志|情况|状态|列表|详情|摘要|原因|时间|次数|数量|信息|结果|对比|差异|内容|方案|建议|步骤|思路|位置|路径|格式|地址)?(?!\.[A-Za-z])"
    r"|(?<!并)(?<!并且)(?<!同时)(?<!再)(?<!然后)(?<!以及)(?<!请)(?:(?:修改|改动|变更|更新|提交|修复|恢复|回归)(?:记录|历史|日志|列表|详情|摘要|次数|时间|差异|对比|内容|情况|方案|建议|步骤|思路)|(?:写入|写回|保存|存入|刷盘|落盘|持久化|导出|清理|清空|移除|删除)(?:历史|详情|摘要|次数|时间|差异|对比|情况|方案|建议|步骤|思路))(?!\.[A-Za-z])"
    rf"|(?:修改|改动|变更|更新|提交|修复|写入|写回|写到|写进|写至|保存|存入|存到|存进|存至|刷盘|落盘|持久化|导出|导出到|导出至|导出为|导出成|清理|清空|移除|删除|新增|添加|重构){_ZH_PERFECTIVE_ASP_PAT}(?:什么|哪些|哪里|哪儿|多少|没有|吗|呢|没)?"
    rf"|(?:谁|何时|什么时候)(?:已经|已|曾|曾经|去|进行|做)?{_ZH_MUT_VERBS_GROUP_PAT}(?:(?:或|或者|还是|与|和|及){_ZH_MUT_VERBS_GROUP_PAT})*"
    r"|恢复(?:与回归)?状态|回归状态",
    re.IGNORECASE,
)
_ZH_STATE_QUESTION_PRED_RE = re.compile(
    r"(?:"
    r"已经|曾经|有没有|有无|是否|是不是|对不对|存不存在|要不要|需不需要|应不应该|"
    r"不可以|不能够|不应该|不能|不会|无法|没法|没办法|无从|难以|未能|未曾|尚未|还未|还没|还没有|并未|并没有|可以|能够|应该"
    r"|(?<![性功智技潜本体电产效万全高低节耗可])能(?![力耗效源级够量])"
    r"|(?<![机领体误聚社协学知工国省市峰年例宴晚舞茶音博展])会(?![话议员长计场晤见餐演报展])"
    r"|可能(?!性)"
    r"|(?<!而)(?<!不得)已(?!经)"
    r"|(?<!不)(?<!未)曾(?!经)"
    r")",
    re.IGNORECASE,
)
_ZH_ACTION_FIRST_STEP_LEAD_RE = re.compile(
    rf"^\s*(?:(?:{_ZH_POLITE_IMPERATIVE_QING_PAT}|帮我|麻烦|烦请|先)\s*)?(?:输出|打印|导出|备份|收集|整理|归档|转储|生成|拉取|提取|抓取|读取|获取)",
    re.IGNORECASE,
)
_ZH_TRANSITIVE_MUT_WITH_OBJ_RE = re.compile(
    r"^\s*(?:"
    rf"(?:{_ZH_STRICT_IMP_ADV_PAT}\s*)+(?:{_ZH_IMPERATIVE_ADV_PAT}\s*)*{_ZH_MUT_VERBS_GROUP_PAT}(?!{_ZH_PERFECTIVE_ASP_PAT}|{_ZH_RESULTATIVE_COMPLEMENT_ONLY_PAT}\s*$)\S+"
    rf"|(?:{_ZH_IMPERATIVE_ADV_PAT}\s*)*(?!{_ZH_STORAGE_PREP_DEST_PAT}){_ZH_MUT_VERBS_GROUP_PAT}(?!{_ZH_PERFECTIVE_ASP_PAT}|{_ZH_RESULTATIVE_COMPLEMENT_ONLY_PAT}\s*$)\S+"
    rf"|(?:{_ZH_IMPERATIVE_ADV_PAT}\s*)*(?:把|将)[^\s，,；;?？]{{1,24}}(?:{_ZH_MUT_VERBS_GROUP_PAT}|导出)(?!{_ZH_PERFECTIVE_ASP_PAT})"
    r")",
    re.IGNORECASE,
)
_ZH_DISPOSAL_COMPLETED_ASPECT_RE = re.compile(
    rf"(?:把|将|给)[^\s，,；;?？]{{1,24}}(?:{_ZH_MUT_VERBS_GROUP_PAT}|导出|导出到|导出至|导出为|导出成){_ZH_PERFECTIVE_ASP_PAT}",
    re.IGNORECASE,
)


def _clause_is_zh_state_question_lead(clause_s: str) -> bool:
    if not clause_s:
        return False
    if _ZH_ACTION_FIRST_STEP_LEAD_RE.search(clause_s) and not _ZH_INTERROGATIVE_CLAUSE_MARKER_RE.search(clause_s):
        return False
    if (
        re.search(
            rf"^\s*(?:(?:{_ZH_POLITE_IMPERATIVE_QING_PAT}|帮我|麻烦|烦请|{_ZH_IMPERATIVE_ADV_PAT})\s*)*(?:{_ZH_MUT_VERBS_GROUP_PAT}|(?:把|将|给)\S)",
            clause_s,
            re.IGNORECASE,
        )
        and not _ZH_INTERROGATIVE_CLAUSE_MARKER_RE.search(clause_s)
    ):
        return False
    if (
        _ZH_LEADING_CLAUSE_QUERY_RE.search(clause_s)
        and not re.search(r"^\s*(?:请问|请教)", clause_s)
        and not _ZH_INTERROGATIVE_CLAUSE_MARKER_RE.search(clause_s)
    ):
        return False
    return bool(_ZH_STATE_QUESTION_PRED_RE.search(clause_s))
_ZH_NEG_MUT_LOOKBEHIND_PAT = (
    r"(?<![不未没勿别])(?<!不要)(?<!禁止)(?<!严禁)(?<!不得)(?<!不可)(?<!不能)"
    r"(?<!不许)(?<!不准)(?<!无需)(?<!无须)(?<!不必)(?<!不用)(?<!切勿)(?<!请勿)(?<!未曾)(?<!没有)"
)
_ZH_MIDCLAUSE_NEGATED_MUT_SPAN_RE = re.compile(
    r"(?:(?:不要|禁止|严禁|不得|不可|不能|不许|不准|无需|无须|不必|不用|切勿|请勿|请不要|千万别|先别|暂时别|未曾|没有|勿)|"
    r"(?:(?<=^)|(?<=[，,；;：:（）()\[\]\s时但且并而请]))别)"
    r"\s*(?:去|直接|随意|擅自|盲目|轻易|顺便|自动|手动)?\s*"
    r"(?:(?:在|向|往|对)[^，,。！？!?\n；;（）()]{1,12}?\s*)?"
    r"(?:修复|修改|改动|变更|更新|写入|写回|写到|写进|写至|保存|存入|存到|存进|存至|刷盘|落盘|导出|"
    r"清理|清空|删除|移除|新增|添加|创建|实现|重构|补齐|回填|迁移|订正|纠正|重写|覆盖|提交|持久化|恢复)"
    r"(?:(?!(?:但|但是|不过|而是|而只|而仅|而(?=\s*(?:修复|修改|改动|更新|新增|添加|创建|实现|重构|补齐|回填|迁移|订正|纠正|重写|覆盖|提交|删除|移除|清理|清空|写入|保存|导出))|(?<![而并尚暂姑权苟])且|并且|同时|然后|再去|只(?=\s*(?:修复|修改|改动|更新|新增|添加|创建|实现|重构|补齐|回填|迁移|订正|纠正|重写|覆盖|提交|删除|移除))|[，,。！？!?\n；;（）()\[\]])).)*",
    re.IGNORECASE,
)
_ZH_MUTATION_INTENT_VERB_RE = re.compile(
    rf"(?:{_ZH_NEG_MUT_LOOKBEHIND_PAT}(?:修复|修改|改动|更新|(?:写入|写回|写到|写进|写至)(?!\s*(?:回复|回答|答复|响应|消息|对话|聊天|评论|终端|控制台|屏幕|标准输出|stdout|stderr))|保存|存入|存到|存进|存至|刷盘|落盘|{_ZH_EXPORT_MUT_PAT}|(?:输出|打印|记录|转储)(?:[^\s，,；;。！？!?]{{0,16}})?(?:到|至|进|入)\s*(?:__path_token__|[`'\"(\[]*[a-z0-9_~./\\:-]+\.[a-z0-9]+|文件|磁盘|数据库)|(?:把|将)[^\s，,；;。！？!?]{{1,24}}导出|(?:(?:把|将)\s*[^\s，,；;。！？!?]{{0,18}}?{_ZH_READONLY_RESOURCE_TARGET_NOUN_PAT}|{_ZH_READONLY_RESOURCE_TARGET_NOUN_PAT})\s*{_ZH_READONLY_STATE_SET_VERB_PAT}\s*只读|清理|清空|删除|移除|新增|添加|创建|实现|重构|补齐|回填|迁移|订正|纠正|重写|覆盖|提交|重命名|改名|(?:移动|复制|拷贝)[^\s，,；;。！？!?]{{0,20}}?(?:到|至|进|入)|替换|重置|回滚|合并|变基|检出|安装|卸载)(?!{_ZH_PERFECTIVE_ASP_PAT}\s*$)|"
    rf"持久化并|恢复并|(?:并|并且|再|然后|同时){_ZH_NEG_MUT_LOOKBEHIND_PAT}(?:持久化|恢复)(?!{_ZH_PERFECTIVE_ASP_PAT})|"
    r"(?:和|以及)\s*(?:持久化|恢复)(?!(?:机制|逻辑|流程|策略|原理|规则|路径|链路|过程|方式|方法|模式|结构|设计|行为|表现|"
    r"记录|历史|日志|情况|状态|列表|详情|摘要|原因|时间|次数|数量|信息|结果|对比|差异|内容|方案|建议|步骤|思路|位置|格式|地址))(?=\S))",
    re.IGNORECASE,
)
_EN_MUTATION_VERB_BASE_PAT = (
    r"(?:fix|repair|resolve|modify|update|write|save|edit|patch|implement|refactor|create|add|append|prepend|insert|upsert|overwrite|truncate|remove|delete|"
    r"clear|drain|apply|mutate|commit|change|rewrite|reconcile|restore|persist|rename|wipe|purge|erase|"
    r"push|revert|rebase|stash|replace|install|uninstall)"
)
SQLITE_UNICODE_WHITESPACE = "".join(chr(cp) for cp in range(0x110000) if chr(cp).isspace())
_SQL_WS_LITERAL = "'" + SQLITE_UNICODE_WHITESPACE.replace("'", "''") + "'"
_EN_MUT_VERB_UNIT_PAT = rf"(?:re-(?:write|create|apply)|{_EN_MUTATION_VERB_BASE_PAT})"
_EN_IO_PAIR_VERB_UNIT_PAT = r"(?:read|load|fetch|sync|import)"
_EN_EXPORT_SLASH_VERB_PAT = (
    rf"(?:(?:{_EN_IO_PAIR_VERB_UNIT_PAT}/)+export(?:/{_EN_IO_PAIR_VERB_UNIT_PAT})*"
    rf"|export(?:/{_EN_IO_PAIR_VERB_UNIT_PAT})+)"
)
_EN_SLASH_VERB_SEQ_PAT = (
    rf"(?:{_EN_MUT_VERB_UNIT_PAT}(?:/(?:{_EN_MUT_VERB_UNIT_PAT}|{_EN_IO_PAIR_VERB_UNIT_PAT}|export))+"
    rf"|{_EN_IO_PAIR_VERB_UNIT_PAT}(?:/{_EN_IO_PAIR_VERB_UNIT_PAT})*/{_EN_MUT_VERB_UNIT_PAT}(?:/(?:{_EN_MUT_VERB_UNIT_PAT}|{_EN_IO_PAIR_VERB_UNIT_PAT}|export))*)"
)
_PURE_SLASH_VERBS_RE = re.compile(
    rf"^(?:{_EN_SLASH_VERB_SEQ_PAT}|{_EN_EXPORT_SLASH_VERB_PAT})$",
    re.IGNORECASE,
)
_EN_MUTATION_VERB_PAT = (
    rf"(?<![a-z0-9_./\\@+~$-])(?:{_EN_SLASH_VERB_SEQ_PAT}|{_EN_MUT_VERB_UNIT_PAT})(?![a-z0-9_./\\@+~$-])"
)
_CJK_NON_CONJ_PAT = (
    r"(?:(?!(?:并且|(?<![合归兼吞])并(?![发行集列])|(?<=[集聚结配符拟耦契吻混组综融闭整磨回场联]合)并(?![发行集列])|"
    r"然后|再去|再|同时|接着|随后))"
)
_CJK_FILENAME_CHAR_PAT = rf"{_CJK_NON_CONJ_PAT}(?![和与及])[\u4e00-\u9fff])"
_UNQUOTED_CJK_FILENAME_CHAR_PAT = (
    rf"{_CJK_NON_CONJ_PAT}"
    r"(?!(?:导出|保存|写入|写回|存入|落盘|刷盘|持久化|覆盖|迁移|输出|转储|备份)(?:到|至|进|入|为|成))"
    r"(?!(?:写|存|刷)(?:到|进|至))"
    r"(?![到至进为成](?=[A-Za-z0-9_@+~$-]+\.[A-Za-z]))"
    r"(?![和与及])[\u4e00-\u9fff])"
)
_SLASH_PATH_CJK_CHAR_PAT = (
    rf"{_CJK_NON_CONJ_PAT}"
    r"(?!(?<=[A-Za-z0-9_@+~$-])[和与及])"
    rf"(?![和与及]\s*(?:请(?!问|教)|帮我|麻烦|直接|顺便)?(?:(?:修改|改动|修复|删除|移除|清理|清空|写入|写回|写到|写进|写至|保存|存入|存到|存进|存至|刷盘|落盘|{_ZH_EXPORT_MUT_PAT}|提交|重写|覆盖|新增|添加|创建|重构|补齐|回填|订正|纠正)|更新(?!(?:目录|文件夹|按钮|视图|面板|弹窗|图标|\.))))"
    r"(?!(?:导出|保存|写入|写回|存入|落盘|刷盘|持久化|覆盖|迁移|输出|转储|备份)(?:到|至|进|入|为|成))"
    r"(?!(?:写|存|刷)(?:到|进|至))"
    r"(?![到至进为成](?=[A-Za-z0-9_@+~$-]+\.[A-Za-z]))"
    r"[\u4e00-\u9fff])"
)
_CJK_FILENAME_STEM_PAT = rf"{_CJK_FILENAME_CHAR_PAT}(?:[A-Za-z0-9_@+~$-]|{_CJK_FILENAME_CHAR_PAT}){{0,31}}"
_UNQUOTED_CJK_FILENAME_STEM_PAT = (
    rf"{_UNQUOTED_CJK_FILENAME_CHAR_PAT}(?:[A-Za-z0-9_@+~$-]|{_UNQUOTED_CJK_FILENAME_CHAR_PAT}){{0,31}}"
)
_MIXED_PATH_SEG_CHAR_PAT = rf"(?:[A-Za-z0-9_./\\@+~$-]|{_SLASH_PATH_CJK_CHAR_PAT})"
_OPT_PATH_LOC_SUFFIX_PAT = r"(?::\d+(?::\d+)?|#L\d+(?:-L?\d+)?)?"
_QUOTED_SPAN_RE = re.compile(
    r"(?:`[^`\n;；。！？!?]{1,120}`|\"[^\"\n;；。！？!?]{1,120}\"|'[^'\n;；。！？!?]{1,120}')"
)
_QUOTED_EXT_END_RE = re.compile(
    rf"\.[A-Za-z][A-Za-z0-9_]{{0,15}}{_OPT_PATH_LOC_SUFFIX_PAT}$"
)
_CJK_LEADING_MUTATION_CLAUSE_GUARD_PAT = (
    r"(?!\s*/?(?:请(?!问|教)|帮我|麻烦|烦请|直接|顺便|再|先)?"
    r"(?:"
    rf"(?:删除|移除|清理|清空|修复|写入|写回|写到|写进|写至|保存|存入|存到|存进|存至|刷盘|落盘|{_ZH_EXPORT_MUT_PAT}|提交|重写|覆盖|新增|添加|创建|实现|重构|补齐|回填|迁移|订正|纠正|持久化|恢复)(?!\.)"
    r"|(?:修改|改动|变更|更新)(?!(?:记录|历史|日志|列表|详情|摘要|报告|说明|文档|指南|手册|按钮|视图|面板|弹窗|图标|组件|页面|卡片|样式|模板|目录|文件夹|\.))"
    r"))"
)
_PATH_OR_EXT_TOKEN_RE = re.compile(
    rf"(?:"
    rf"(?<=[`'\"]){_CJK_FILENAME_STEM_PAT}\.[A-Za-z][A-Za-z0-9_]{{0,15}}{_OPT_PATH_LOC_SUFFIX_PAT}(?=[`'\"])"
    rf"|(?<=[A-Za-z0-9_]){_CJK_LEADING_MUTATION_CLAUSE_GUARD_PAT}\s+{_UNQUOTED_CJK_FILENAME_STEM_PAT}\.[A-Za-z][A-Za-z0-9_]{{0,15}}{_OPT_PATH_LOC_SUFFIX_PAT}(?![A-Za-z0-9_@+~$-])"
    rf"|(?<=(?:查询|查看|检查|检视|读取|分析|审计|对比|比较))\s*/?{_UNQUOTED_CJK_FILENAME_STEM_PAT}\.[A-Za-z][A-Za-z0-9_]{{0,15}}{_OPT_PATH_LOC_SUFFIX_PAT}(?![A-Za-z0-9_@+~$-])"
    rf"|(?<=[和与及]){_CJK_LEADING_MUTATION_CLAUSE_GUARD_PAT}\s*/?{_UNQUOTED_CJK_FILENAME_STEM_PAT}\.[A-Za-z][A-Za-z0-9_]{{0,15}}{_OPT_PATH_LOC_SUFFIX_PAT}(?![A-Za-z0-9_@+~$-])"
    rf"|(?<![A-Za-z0-9_./\\@+~$-])[A-Za-z]:[/\\]+(?![/\\]){_MIXED_PATH_SEG_CHAR_PAT}*(?:\.[A-Za-z][A-Za-z0-9_]{{0,15}})?{_OPT_PATH_LOC_SUFFIX_PAT}(?![A-Za-z0-9_./\\@+~$-])"
    rf"|(?<![A-Za-z0-9_./\\@+~$-])(?:(?:\.{{0,2}}[/\\]+)(?![/\\]){_MIXED_PATH_SEG_CHAR_PAT}+|[A-Za-z0-9_@+~$-]{_MIXED_PATH_SEG_CHAR_PAT}*)\.[A-Za-z][A-Za-z0-9_]{{0,15}}{_OPT_PATH_LOC_SUFFIX_PAT}(?![A-Za-z0-9_./\\@+~$-])"
    rf"|(?<![A-Za-z0-9_./\\@+~$-])\.{{1,2}}[/\\]+(?![/\\]){_MIXED_PATH_SEG_CHAR_PAT}+(?![A-Za-z0-9_./\\@+~$-])"
    rf"|(?<![A-Za-z0-9_./\\@+~$-])/?[A-Za-z0-9_@+~$-][A-Za-z0-9_./\\@+~$-]*[/\\]{_SLASH_PATH_CJK_CHAR_PAT}{_MIXED_PATH_SEG_CHAR_PAT}*(?![A-Za-z0-9_./\\@+~$-])"
    rf"|(?<![\w./\\@+~$-])/+[A-Za-z0-9_.\\@+~$-]*{_SLASH_PATH_CJK_CHAR_PAT}{_MIXED_PATH_SEG_CHAR_PAT}*(?![A-Za-z0-9_./\\@+~$-])"
    r"|(?<![A-Za-z0-9_./\\@+~$-])(?:\.{0,2}[/\\]+(?![/\\]))?[A-Za-z0-9_.@+~$-]*[/\\]+[A-Za-z0-9_.@+~$-]+(?![A-Za-z0-9_./\\@+~$-])"
    r")"
)
_EN_SENTENCE_SPLIT_RE = re.compile(
    r"(?:[\n;；。！？]+|[!?]+(?=\s|$)|(?<!\be\.g)(?<!\bi\.e)(?<!\betc)(?<!\bvs)\.(?=\s|$))+",
    re.IGNORECASE,
)
_EN_LIGHT_RO_TARGET_UNIT_PAT = (
    rf"(?:(?:the|this|that|these|those|our|its|your|a|an|all|any|local|target|primary|secondary|active|current)\s+){{0,3}}"
    rf"(?:{_EN_READONLY_RESOURCE_TARGET_NOUN_PAT}(?:\s+mode)?|__path_token__|\.[a-z][a-z0-9_.-]{{1,30}}|{_EN_STD_EXTENSIONLESS_REPO_FILE_PAT})"
)
_EN_LIGHT_MUTATION_VP_PAT = (
    r"(?<![a-z0-9_./\\@+~$-])(?:"
    r"(?:make|perform)\s+(?:(?:the|any|some|all|these|those|a|an)\s+)?"
    r"(?:(?:necessary|required|needed|appropriate|corresponding|relevant|minimal|proper|small|minor|code)\s+)*"
    r"(?:changes?|fixes?|updates?|edits?|modifications?|adjustments?|repairs?|patches?|improvements?)"
    r"|(?:move|copy)\s+(?:__path_token__|it|them|(?:(?:the|this|that|these|those|all|any|old|stale|existing)\s+){0,2}[a-z0-9_.-]+)\s+(?:to|into|onto)\b"
    r"|drop\s+(?:(?:the|this|that|these|those|all|any|unused|old|stale|temp|temporary|existing)\s+){0,2}(?:tables?|columns?|indexes|indices|views?|schemas?|databases?|collections?|triggers?|constraints?)\b"
    rf"|{_EN_GIT_MUT_CMD_PAT}"
    rf"|{_EN_SHELL_FILE_MUT_CMD_PAT}"
    r"|merge\s+(?:--[a-z0-9-]+|(?:into|from|with)\s+\S+|__path_token__|(?:(?:the|this|that|our|current|feature|target|upstream|remote|local)\s+){0,2}[a-z0-9_./-]+)(?!\s+(?:conflicts?|strategies|strategy|policies|policy|history|histories|logs?|status|bases?|commits?|requests?|prs?)\b)"
    r"|stage\s+(?:--[a-z0-9-]+|__path_token__|it|them|all\b|everything\b|(?:(?:the|this|that|these|those|all|any|our|modified|tracked|new|updated|changed|pending)\s+){0,2}(?:__path_token__|changes?|files?|edits?|modifications?|updates?|patches?|hunks?|lines?|[a-z0-9_./-]+\.[a-z0-9]+))"
    r"|checkout\s+(?:-[a-zA-Z0-9]+\s+|--[a-z0-9-]+\s+)*(?:--\s+)?(?:__path_token__|(?:(?:the|this|that|a|an|new|target|remote|local)\s+){0,2}[a-z0-9_./-]+)"
    r"|clean\s+(?:up\s+)?(?:-[a-zA-Z0-9]+\b|--[a-z0-9-]+\b|__path_token__|it\b|them\b|(?:(?:the|this|that|these|those|all|any|our|local|old|stale|temp|temporary|unused|build|dist|target|output|cache|working)\s+){1,3}[a-z0-9_./-]+)"
    r"|reset\s+(?:--(?:hard|soft|mixed|merge|keep)\b|HEAD\b|__path_token__|it\b|them\b|(?:(?:the|this|that|these|those|all|any|our|local|current)\s+){1,2}[a-z0-9_./-]+)"
    rf"|{_EN_READONLY_MUT_ACTION_BASE_VERB_PAT}\s+"
    rf"{_EN_LIGHT_RO_TARGET_UNIT_PAT}(?:\s*(?:,\s*(?:(?:and|or)\s+)?|\s+(?:and|or|&)\s+){_EN_LIGHT_RO_TARGET_UNIT_PAT})*\s+"
    r"(?:(?:to(?:\s+be)?|as|into|in)\s+)?(?:read[\s-]?only|readonly)"
    r")(?![a-z0-9_./\\@+~$-])"
)
_EN_IMPERATIVE_PLEASE_MUTATION_RE = re.compile(
    rf"(?:^|[，,\s])(?:\b(?:please(?:,\s*|\s+)|just\s+)|(?:{_ZH_POLITE_IMPERATIVE_QING_PAT}|帮我|麻烦|烦请|请帮我)\s*)(?:{_EN_PRE_QUERY_ADV_STEP_PAT}){{0,6}}(?:{_EN_MUTATION_VERB_PAT}|{_EN_LIGHT_MUTATION_VP_PAT})",
    re.IGNORECASE,
)
_EN_POLITE_MIND_MUT_GERUND_PAT = _EN_EARLY_MIND_MUT_GERUND_PAT
_EN_COORD_OR_SEQ_MUTATION_RE = re.compile(
    rf"(?:(?<![a-z0-9_])(?:and|or|but|however|yet|instead|rather|then|also|otherwise|else(?!\s+if\b))(?![a-z0-9_])|(?:并(?:且)?|同时|然后|再(?:去)?|接着|随后|否则|不然|但(?:是)?|不过|然而|而是)|[，,]|(?:\s+--?\s+|(?<!\s)--|--(?![a-zA-Z0-9_])))\s*"
    rf"(?:{_EN_PRE_QUERY_ADV_STEP_PAT}|(?:{_ZH_POLITE_IMPERATIVE_QING_PAT}|帮我|麻烦|烦请|并(?:且)?|同时|然后|再(?:去)?|接着|随后|否则|不然|但(?:是)?|不过|然而|而是)\s*|"
    r"(?:(?<![a-z0-9_])(?:but|however|yet|instead|rather)(?![a-z0-9_])\s+)|"
    r"(?:(?:can|could|would|will)\s+you(?:\s+(?:please|kindly|just|go\s+ahead\s+and|help(?:\s+(?:me|us))?(?:\s+to)?))?|go\s+ahead\s+and)\s+){0,8}"
    rf"(?:{_EN_MUTATION_VERB_PAT}|{_EN_LIGHT_MUTATION_VP_PAT}|(?:would|do)\s+you\s+mind\s+(?!not\b)(?:{_EN_PRE_QUERY_ADV_STEP_PAT}){{0,4}}{_EN_POLITE_MIND_MUT_GERUND_PAT}\b)",
    re.IGNORECASE,
)
_EN_EXPLANATORY_HEAD_PAT = (
    r"\b(?:how(?:\s+best|\s+not)?|whether(?:\s+or\s+not)?|why|when|where|what|which|"
    r"ways?|steps?|options?|approaches?|methods?|plans?|proposals?|ideas?|recommendations?|suggestions?|guides?|instructions?)\b"
)
_EN_EXPLANATORY_STANDALONE_LEAD_RE = re.compile(
    rf"^\s*{_EN_STANDALONE_INTERROGATIVE_PAT}",
    re.IGNORECASE,
)
_EN_EXPLANATORY_HEAD_ONLY_RE = re.compile(_EN_EXPLANATORY_HEAD_PAT, re.IGNORECASE)
_EN_IF_WHETHER_ONLY_RE = re.compile(r"\b(?:if|whether)\b", re.IGNORECASE)
_EN_TO_SPACE_ONLY_RE = re.compile(r"\bto\s+", re.IGNORECASE)
_EN_NEEDS_TO_SPACE_ONLY_RE = re.compile(r"\bneeds?\s+to\s+", re.IGNORECASE)


class _LinearExplanatoryClauseMatcher:
    """Strictly O(N) drop-in matcher for `_EN_EXPLANATORY_CLAUSE_RE.search(prefix)`."""

    @staticmethod
    def search(text: str) -> bool:
        if _EN_EXPLANATORY_STANDALONE_LEAD_RE.search(text) is not None:
            return True
        if _EN_TO_SPACE_ONLY_RE.search(text) is None:
            return False
        for seg in re.split(r"[\n;]", text):
            if not seg:
                continue
            last_to: re.Match[str] | None = None
            for tm in _EN_TO_SPACE_ONLY_RE.finditer(seg):
                last_to = tm
            if last_to is None:
                continue
            if _EN_EXPLANATORY_HEAD_ONLY_RE.search(seg, 0, last_to.start()) is not None:
                return True
            last_needs: re.Match[str] | None = None
            for nm in _EN_NEEDS_TO_SPACE_ONLY_RE.finditer(seg):
                last_needs = nm
            if last_needs is not None and _EN_IF_WHETHER_ONLY_RE.search(seg, 0, last_needs.start()) is not None:
                return True
        return False


_EN_EXPLANATORY_CLAUSE_RE = _LinearExplanatoryClauseMatcher()
_EN_INDIRECT_SINGLE_HEAD_VERB_PAT = (
    rf"(?:{_EN_MUTATION_VERB_PAT}|(?<![a-z0-9_])(?:make|perform|move|copy|drop|git|rm|mv|cp|chmod|chown|mkdir|rmdir|touch|"
    r"merge|stage|checkout|clean|reset|set|mark|mount|remount|bind|open|configure|expose|switch|flip|toggle|turn|"
    r"convert|transition|put|place|lock|flag|declare|define|"
    r"read|load|fetch|sync|retry|flush|reload|replay|parse|validate|import|export|"
    r"inspect|check|review|verify|audit|analyze|analyse|"
    r"diagnose|detect|monitor|examine|trace|query|"
    r"find|locate|test|run)(?![a-z0-9_]))"
)
_EN_INDIRECT_CLAUSE_OBJ_WORD_PAT = (
    r"(?!(?:and|or|then|also|to|in\s+order\s+to|so\s+as\s+to)\b)[^\s\n;,]{1,48}"
)
_EN_INDIRECT_VP_PRE_VERB_ADV_PAT = (
    r"(?:(?!(?:then|now|please|kindly|immediately|directly|first)\b)"
    r"(?:[a-z]+ly|often|always|sometimes|never|already|still|just|also)\s+)"
)
_EN_INDIRECT_SINGLE_VP_FULL_RE = re.compile(
    rf"{_EN_INDIRECT_VP_PRE_VERB_ADV_PAT}{{0,3}}{_EN_INDIRECT_SINGLE_HEAD_VERB_PAT}(?:\s+{_EN_INDIRECT_CLAUSE_OBJ_WORD_PAT}){{0,6}}",
    re.IGNORECASE,
)
_EN_INDIRECT_BASE_SUBJ_AUX_PAT = (
    r"(?:"
    r"(?:(?:the|these|those|our|all|any)\s+)?(?:we|i|you|they|[a-z0-9_.-]+s?)\s+(?:can|could|should|would|will|do|does|did|may|might)\s+"
    r"|(?:we|i|you|they|(?:(?:the|these|those|our|all)\s+)?[a-z0-9_.-]+s(?<!ss)(?<![ui]s)(?<!alias)(?<!canvas)(?<!bias)(?<!atlas)(?<!gas)(?<!lens))\s+"
    r")"
)
_EN_INDIRECT_EXPLAIN_LEAD_RE = re.compile(
    rf"^\s*(?:{_EN_PRE_QUERY_ADV_STEP_PAT}){{0,8}}(?:explain|describe|clarify|understand|summarize|summarise|walk\s+(?:(?:me|us)\s+)?through|(?:suggest|propose|recommend|outline|advise)(?=\s+(?:how|why|whether|what|which|ways?|steps?|options?|approaches?)\b)|tell\s+(?:me|us)|let\s+(?:me|us)\s+know)\b",
    re.IGNORECASE,
)
_EN_INDIRECT_HOW_WHETHER_SUBJ_RE = re.compile(
    rf"\b(?:how|whether)\s+{_EN_INDIRECT_BASE_SUBJ_AUX_PAT}",
    re.IGNORECASE,
)


class _LinearEmbeddedIndirectClauseMatcher:
    """Strictly O(N) comma-split matcher replacing exponential backtracking `_EN_EMBEDDED_INDIRECT_CLAUSE_RE`."""

    @staticmethod
    def search(text: str) -> bool:
        m_lead = _EN_INDIRECT_EXPLAIN_LEAD_RE.match(text)
        if m_lead is None:
            return False
        lead_end = m_lead.end()
        if text.find("\n", lead_end) >= 0 or text.find(";", lead_end) >= 0:
            return False
        first_comma = text.find(",", lead_end)
        scan_end = len(text) if first_comma < 0 else first_comma
        has_tail_chunks = False
        if first_comma >= 0:
            tail_raw = text[first_comma + 1 :].strip()
            if tail_raw.endswith(","):
                if not tail_raw[:-1].strip():
                    # Input ended with two or more empty trailing commas like `"Explain how we read,,"`
                    return False
                tail_raw = tail_raw[:-1].strip()
            if tail_raw:
                has_tail_chunks = True
                for raw_ch in tail_raw.split(","):
                    ch = raw_ch.strip()
                    if not ch or _EN_INDIRECT_SINGLE_VP_FULL_RE.fullmatch(ch) is None:
                        return False
        eff_first_end = scan_end
        while eff_first_end > lead_end and text[eff_first_end - 1].isspace():
            eff_first_end -= 1
        for m_hw in _EN_INDIRECT_HOW_WHETHER_SUBJ_RE.finditer(text, lead_end, scan_end):
            hw_end = m_hw.end()
            while hw_end < eff_first_end and text[hw_end].isspace():
                hw_end += 1
            span_len = eff_first_end - hw_end
            if span_len <= 0:
                if not has_tail_chunks:
                    continue
                return False
            if span_len > 450:
                continue
            if _EN_INDIRECT_SINGLE_VP_FULL_RE.fullmatch(text, hw_end, eff_first_end) is not None:
                return True
        return False


_EN_EMBEDDED_INDIRECT_CLAUSE_RE = _LinearEmbeddedIndirectClauseMatcher()
_EN_TO_MUTATION_RE = re.compile(
    rf"(?<![a-z0-9_])(?:in\s+order\s+to|so\s+as\s+to|to)\s+(?:{_EN_PRE_QUERY_ADV_STEP_PAT}){{0,6}}(?:{_EN_MUTATION_VERB_PAT}|{_EN_LIGHT_MUTATION_VP_PAT})",
    re.IGNORECASE,
)
_EN_EXP_TO_DIRECT_END_RE = re.compile(
    r"(?:"
    r"\b(?:how(?:\s+best|\s+not)?|whether(?:\s+or\s+not)?|why|when|where)\s+"
    r"|\b(?:ways?|steps?|options?|approaches?|methods?|plans?|proposals?|ideas?|recommendations?|suggestions?|guides?|instructions?)\s+"
    r"|\b(?:do|does|did|should|would|could|can|may|might)\s+(?:we|i|you|they|it)\s+need\s+"
    r")$",
    re.IGNORECASE,
)
_EN_EXP_TO_WHAT_WHICH_RE = re.compile(r"\b(?:what|which)\b.*\s+$", re.IGNORECASE)
_EN_EXP_TO_MODAL_END_RE = re.compile(
    r"\b(?:needs?|ought|used|has|have|had|tends?|tries|tried|attempts?|attempted)\s+$",
    re.IGNORECASE,
)
_EN_EXP_TO_COORD_END_RE = re.compile(
    r"(?:,\s*(?:(?:and|or)\s+)?|\b(?:and|or)\s+)(?:(?:then|also|[a-z]+ly)\s+)*$",
    re.IGNORECASE,
)
_EN_EXP_TO_VERB_TOKEN_RE = re.compile(
    r"\bto\s+(?:[a-z]+ly\s+)*[a-z][a-z0-9_./-]*",
    re.IGNORECASE,
)
_EN_NEEDS_WORD_ONLY_RE = re.compile(r"\bneeds?\b", re.IGNORECASE)


class _LinearExplanatoryToPrefixMatcher:
    """Strictly O(N) suffix-first matcher replacing O(N^3) `_EN_EXPLANATORY_TO_PREFIX_RE`."""

    @staticmethod
    def search(text: str) -> bool:
        seg = text.rsplit("\n", 1)[-1].rsplit(";", 1)[-1]
        if not seg:
            return False
        if _EN_EXP_TO_DIRECT_END_RE.search(seg) is not None:
            return True
        last_comma_seg = seg.rsplit(",", 1)[-1]
        if _EN_EXP_TO_WHAT_WHICH_RE.search(last_comma_seg) is not None:
            return True
        m_mod = _EN_EXP_TO_MODAL_END_RE.search(seg)
        if m_mod is not None and (
            _EN_EXPLANATORY_HEAD_ONLY_RE.search(seg, 0, m_mod.start()) is not None
            or _EN_IF_WHETHER_ONLY_RE.search(seg, 0, m_mod.start()) is not None
        ):
            return True
        m_coord = _EN_EXP_TO_COORD_END_RE.search(seg)
        if m_coord is not None:
            last_to_v: re.Match[str] | None = None
            for tv in _EN_EXP_TO_VERB_TOKEN_RE.finditer(seg, 0, m_coord.start()):
                last_to_v = tv
            if last_to_v is not None:
                if _EN_EXPLANATORY_HEAD_ONLY_RE.search(seg, 0, last_to_v.start()) is not None:
                    return True
                last_nw: re.Match[str] | None = None
                for nw in _EN_NEEDS_WORD_ONLY_RE.finditer(seg, 0, last_to_v.start()):
                    last_nw = nw
                if last_nw is not None and _EN_IF_WHETHER_ONLY_RE.search(seg, 0, last_nw.start()) is not None:
                    return True
        return False


_EN_EXPLANATORY_TO_PREFIX_RE = _LinearExplanatoryToPrefixMatcher()
_EN_PURE_PROCESS_META_NOUN_PAT = (
    r"(?:flows?|workflows?|logics?|mechanisms?|behaviors?|behaviours?|lifecycles?|pipelines?|processes|process|"
    r"semantics|patterns?|designs?|architectures?|strategies|strategy|handlings?|handlers?|paths?|phases?|stages?|"
    r"steps?|modes?|loops?|cycles?|sequences?|order|ordering|timings?|operations?|functions?|functionality|functionalities|"
    r"methods?|procedures?|routines?|implementations?|calls?|apis?|interfaces?)"
)
_EN_PREP_KW_PAT = (
    r"(?:in|on|for|of|from|under|within|across|inside|into|between|at|by|with|without|via|through|"
    r"during|after|before|around|over|against|per|upon)"
)
_EN_PREP_OBJ_WORD_PAT = (
    rf"(?!(?:and|or|then|also|please|{_EN_PREP_KW_PAT})\b)[`'\"(\[]*[A-Za-z0-9_.:#-]+[`'\")\]]*"
)
_EN_OPT_NP_PREP_QUAL_PAT = (
    rf"(?:\s+{_EN_PREP_KW_PAT}\s+"
    rf"(?:[`'\"(\[]*(?:the|this|that|these|those|our|its|your|my|their|a|an)\s+)?"
    rf"{_EN_PREP_OBJ_WORD_PAT}(?:\s+{_EN_PREP_OBJ_WORD_PAT}){{0,3}}){{0,3}}"
)
_EN_ABSTRACT_METRIC_SPEC_NOUN_PAT = (
    r"(?:formats?|syntax|protocols?|mappings?|latenc(?:y|ies)|throughput|performance|overhead|speed|rates?)"
)
_EN_ABSTRACT_SPEC_OR_METRIC_HEAD_NOUN_PAT = (
    rf"(?:hooks?|callbacks?|contracts?|schemas?|rules?|policies|policy|{_EN_ABSTRACT_METRIC_SPEC_NOUN_PAT})"
)
_EN_DATA_OBSERVATION_HEAD_NOUN_PAT = (
    r"(?:histories|history|logs?|records?|status|states?|summary|summaries|reports?|details)"
)
_EN_NP_MODIFIER_HEAD_NOUN_PAT = (
    rf"(?:{_EN_PURE_PROCESS_META_NOUN_PAT}|{_EN_ABSTRACT_SPEC_OR_METRIC_HEAD_NOUN_PAT}|"
    rf"{_EN_DATA_OBSERVATION_HEAD_NOUN_PAT}(?!\s+(?:to|into|as)\b))"
)
_EN_PURE_NON_NOUN_MUT_VERB_PAT = (
    r"(?:re-(?:write|create|apply)|repair|resolve|modify|implement|create|add|remove|delete|"
    r"clear|drain|apply|mutate|rewrite|reconcile|restore|persist|save|"
    r"append|prepend|insert|upsert|overwrite|truncate|rename|wipe|purge|erase|"
    r"revert|rebase|stash|replace|install|uninstall)"
)
_EN_SLASH_VERB_MOD_PAT = (
    rf"(?<![a-z0-9_./\\@+~$-])(?:{_EN_SLASH_VERB_SEQ_PAT}|{_EN_EXPORT_SLASH_VERB_PAT})(?![a-z0-9_./\\@+~$-])"
)
_EN_QUERY_MODIFIER_LEAD_PAT = (
    r"(?:explain|describe|review|inspect|check|analyze|analyse|summarize|summarise|compare|audit|show|trace|"
    r"clarify|confirm|understand|determine|identify|explore|examine|assess|evaluate|walk\s+(?:(?:me|us)\s+)?through|look\s+(?:at|into))"
)
_EN_COORD_MODIFIER_PREFIX_RE = re.compile(
    rf"\b(?:the|this|that|these|those|our|its|your|my|their|a|an|of|for|in|on|about|{_EN_QUERY_MODIFIER_LEAD_PAT})"
    rf"\s+{_EN_MUTATION_VERB_PAT}(?:\s*,\s*{_EN_MUTATION_VERB_PAT})*(?:\s*,)?\s*$",
    re.IGNORECASE,
)
_EN_STRICT_COORD_MODIFIER_PREFIX_RE = re.compile(
    rf"(?:"
    rf"\b(?:the|this|that|these|those|our|its|your|my|their|a|an|of|for|in|on|about|{_EN_QUERY_MODIFIER_LEAD_PAT})"
    rf"\s+(?:{_EN_SLASH_VERB_MOD_PAT}|{_EN_MUTATION_VERB_PAT}(?:\s*,\s*{_EN_MUTATION_VERB_PAT})+(?:\s*,)?)"
    r"|\b(?:the|this|that|these|those|our|its|your|my|their|a|an|of|for|in|on|about|"
    r"explain|describe|summarize|summarise|clarify|understand|walk\s+(?:(?:me|us)\s+)?through)"
    rf"\s+{_EN_PURE_NON_NOUN_MUT_VERB_PAT}"
    rf")\s*$",
    re.IGNORECASE,
)
_EN_PURE_EXPLAIN_SENTENCE_RE = re.compile(
    rf"^\s*(?:{_EN_PRE_QUERY_ADV_STEP_PAT}){{0,8}}(?:explain|describe|summarize|summarise|clarify|understand|walk\s+(?:(?:me|us)\s+)?through|compare|(?:suggest|propose|recommend|outline|advise)(?=\s+(?:how|why|whether|what|which|ways?|steps?|options?|approaches?)\b))\b",
    re.IGNORECASE,
)
_EN_HOMOGRAPH_IO_MODIFIER_PREFIX_RE = re.compile(
    rf"\b(?:the|this|that|these|those|our|its|your|my|their|a|an|of|for|in|on|about|{_EN_QUERY_MODIFIER_LEAD_PAT})"
    rf"\s+(?:read|load|fetch|sync|retry|flush|reload|replay|import)"
    rf"(?:\s*,\s*(?:{_EN_MUTATION_VERB_PAT}|read|load|fetch|sync|retry|flush|reload|replay|parse|validate|import))*(?:\s*,)?\s*$",
    re.IGNORECASE,
)
_EN_NON_HEAD_DET_OR_PRON_PAT = (
    r"(?:the|this|that|these|those|a|an|my|our|your|its|their|it|them|him|her|me|us|you|"
    r"all|any|some|each|every|both|no|none|either|neither|__path_token__|please|then|also)"
)
_EN_DEFECT_OR_STATE_OBJ_ADJ_PAT = (
    r"(?:stale|old|broken|duplicate|duplicated|invalid|expired|missing|corrupt|corrupted|bad|dirty|"
    r"unused|orphan|orphaned|pending|failed|dead|temp|temporary|new|all|any|existing|current|local|remote)"
)
_EN_EXPLAIN_MOD_VERB_WORD_PAT = (
    rf"(?:{_EN_PURE_NON_NOUN_MUT_VERB_PAT}|{_EN_SLASH_VERB_MOD_PAT}|"
    r"read|load|fetch|sync|retry|flush|reload|replay|import|export|parse|validate|transform|format|filter|"
    r"build|compile|render|init|initialize|open|close|start|stop|pause|resume|send|receive|emit|consume|"
    r"publish|subscribe|encode|decode|serialize|deserialize|lock|unlock|acquire|release|push|pop|enqueue|"
    r"dequeue|backup|dump|upload|download|mount|unmount|connect|disconnect|login|logout|enable|disable)"
)
_EN_EXPLAIN_SHARED_DET_MOD_PREFIX_RE = re.compile(
    rf"\b(?:the|this|that|these|those|our|its|your|my|their|a|an)\s+"
    rf"{_EN_EXPLAIN_MOD_VERB_WORD_PAT}(?:\s+(?:from|to|into|as)\s+(?!{_EN_NON_HEAD_DET_OR_PRON_PAT}\b)[a-z][a-z0-9_.-]*)?"
    rf"(?:\s*,\s*{_EN_EXPLAIN_MOD_VERB_WORD_PAT}(?:\s+(?:from|to|into|as)\s+(?!{_EN_NON_HEAD_DET_OR_PRON_PAT}\b)[a-z][a-z0-9_.-]*)?)*(?:\s*,)?\s*$",
    re.IGNORECASE,
)
_EN_COORD_ANY_BARE_HEAD_NOUN_SUFFIX_RE = re.compile(
    rf"(?:(?:\s*,\s*(?:(?:and|or)\s+)?|\s+(?:and|or)\s+){_EN_MUTATION_VERB_PAT})*\s+"
    rf"(?!{_EN_NON_HEAD_DET_OR_PRON_PAT}\b|{_EN_DEFECT_OR_STATE_OBJ_ADJ_PAT}\b)"
    rf"(?:"
    rf"(?:{_EN_PURE_PROCESS_META_NOUN_PAT}|{_EN_ABSTRACT_SPEC_OR_METRIC_HEAD_NOUN_PAT})\b(?=\s+(?:{_EN_PREP_KW_PAT}|and|or)\b|\s*$|\s*[,.;:!?)\]])"
    rf"|[a-z][a-z0-9_-]*\b(?!\s+(?:to|into|as)\b)(?:"
    rf"(?=\s+(?:{_EN_PREP_KW_PAT}|and|or)\b|\s*$|\s*[,.;:!?)\]])"
    rf"|\s+(?!{_EN_NON_HEAD_DET_OR_PRON_PAT}\b|{_EN_DEFECT_OR_STATE_OBJ_ADJ_PAT}\b|{_EN_PREP_KW_PAT}\b|and\b|or\b)[a-z][a-z0-9_-]*\b(?=\s+(?:in|for|of|on|within|across|from|under)\b)"
    rf")"
    rf")",
    re.IGNORECASE,
)
_EN_COORD_PURE_PROCESS_HEAD_SUFFIX_RE = re.compile(
    rf"(?:(?:\s*,\s*(?:(?:and|or)\s+)?|\s+(?:and|or)\s+){_EN_MUTATION_VERB_PAT})*\s+"
    rf"(?:{_EN_PURE_PROCESS_META_NOUN_PAT}|{_EN_ABSTRACT_METRIC_SPEC_NOUN_PAT})\b",
    re.IGNORECASE,
)
_EN_IO_COUNTERPART_VERB_RE = re.compile(
    r"^(?:write|save|persist|restore)\b",
    re.IGNORECASE,
)
_EN_EXPORT_OBJ_WORD_PAT = (
    r"(?!(?:to|into|as|and|or|then|also|please|how|why|whether|what|when|where|which|who)\b)"
    r"[`'\"(\[]*[a-z0-9_.-]+[`'\")\]]*"
)
_EN_EXPORT_OBJ_NP_UNIT_PAT = rf"{_EN_EXPORT_OBJ_WORD_PAT}(?:\s+{_EN_EXPORT_OBJ_WORD_PAT}){{0,15}}"
_EN_EXPORT_COMPOUND_ARTIFACT_NOUN_PAT = (
    r"(?:logs?|trails?|records?|events?|history|histories|reports?|results?|summaries|summary|"
    r"data|outputs?|metrics?|stats|statistics|entries|items?|rows?|tables?|files?|artifacts?|"
    r"snapshots?|dumps?|notes?|details)"
)
_EN_PURE_CLAUSE_SPLIT_VERBS_PAT = (
    r"(?:explain|describe|summarize|summarise|clarify|confirm|understand|determine|identify|"
    r"explore|examine|assess|evaluate|investigate|diagnose|analyze|analyse|verify|inspect|"
    r"show|shows|display|displays|print|prints|list|lists|find|finds|locate|locates|search|searches|"
    r"observe|observes|monitor|monitors|track|tracks|watch|watches|"
    r"walk\s+(?:(?:me|us)\s+)?through|look\s+(?:at|into)|figure\s+out|tell\s+(?:me|us)|let\s+(?:me|us)\s+know|"
    r"compare|compares|relate|relates|map|maps|belong|belongs|refer|refers|connect|connects|"
    r"link|links|point|points|lead|leads|correspond|corresponds|"
    r"(?:view|views|get|gets)\s+(?!(?:to|into|as|and|or|then|also)\b)[`'\"(\[]*[a-z0-9_]+|"
    r"(?:audit|audits|check|checks|review|reviews|query|queries|trace|traces|diff|diffs|report|reports|read|reads|count|counts)"
    rf"\s+(?!(?:to|into|as|and|or|then|also)\b)(?!{_EN_EXPORT_COMPOUND_ARTIFACT_NOUN_PAT}(?:\s*,|\s+(?:to|into|as|and|or|from|in|on|for|of|by|with|under|since|after|before|during|between|across|per|without|within)\b))[`'\"(\[]*[a-z0-9_]+)"
)
_EN_EXPORT_NON_CLAUSE_COORD_PAT = (
    rf"(?:\s*,\s*(?:(?:and|or)\s+)?|\s+(?:and|or)\s+)"
    rf"(?!{_EN_PURE_CLAUSE_SPLIT_VERBS_PAT}\b|{_EN_MUTATION_VERB_PAT}\b)"
)
_EN_EXPORT_MODIFIER_PREFIX_RE = re.compile(
    rf"\b(?:the|this|that|these|those|our|its|your|my|their|a|an|of|for|in|on|about|{_EN_QUERY_MODIFIER_LEAD_PAT})"
    rf"\s+(?:{_EN_EXPLAIN_MOD_VERB_WORD_PAT}|{_EN_EXPORT_SLASH_VERB_PAT})"
    rf"(?:\s+(?:from|to|into|as)\s+(?!{_EN_NON_HEAD_DET_OR_PRON_PAT}\b)[a-z][a-z0-9_.-]*)?"
    rf"(?:\s*,\s*(?:{_EN_EXPLAIN_MOD_VERB_WORD_PAT}|{_EN_EXPORT_SLASH_VERB_PAT})(?:\s+(?:from|to|into|as)\s+(?!{_EN_NON_HEAD_DET_OR_PRON_PAT}\b)[a-z][a-z0-9_.-]*)?)*(?:\s*,)?\s*$",
    re.IGNORECASE,
)
_EN_EXPORT_DEST_CLAUSE_RE = re.compile(
    rf"(?:^\s*(?:(?:please|kindly|just)\s+)*|(?:(?<![a-z0-9_])(?:and|or|but|however|yet|instead|rather|then|also)(?![a-z0-9_])|(?:并(?:且)?|同时|然后|再(?:去)?|接着|随后|但(?:是)?|不过|然而|而是)|[，,]|(?:\s+--?\s+|(?<!\s)--|--(?![a-zA-Z0-9_])))\s*(?:{_EN_PRE_QUERY_ADV_STEP_PAT}|(?<![a-z0-9_])(?:but|however|yet|instead|rather)(?![a-z0-9_])\s+|(?:但(?:是)?|不过|然而|而是)\s*){{0,6}})"
    rf"(?:(?:{_EN_IO_PAIR_VERB_UNIT_PAT}/)+)?export\b(?!\s+of\b)(?:\s+{_EN_EXPORT_OBJ_NP_UNIT_PAT}(?:{_EN_EXPORT_NON_CLAUSE_COORD_PAT}{_EN_EXPORT_OBJ_NP_UNIT_PAT}){{0,11}})?\s+(?:to|into|as)\s+\S+",
    re.IGNORECASE,
)
_EN_RECORD_DEST_MOD_PAT = (
    r"(?:the|a|an|this|that|these|those|our|its|your|my|their|"
    r"local|remote|target|output|current|existing|new|temp|temporary|persistent|durable|audit|event|json|csv|sql|sqlite)"
)
_EN_RECORD_DEST_NOUN_PAT = (
    r"(?:disk|disks|file|files|db|dbs|database|databases|sqlite|table|tables|"
    r"ledger|ledgers|store|stores|storage|journal|journals|outbox|inbox|log|logs|[a-z0-9_./-]+\.[a-z0-9]+)"
)
_EN_RECORD_DEST_CLAUSE_RE = re.compile(
    rf"(?:^\s*(?:(?:please|kindly|just)\s+)*|(?:(?<![a-z0-9_])(?:and|or|but|however|yet|instead|rather|then|also)(?![a-z0-9_])|(?:并(?:且)?|同时|然后|再(?:去)?|接着|随后|但(?:是)?|不过|然而|而是)|[，,]|(?:\s+--?\s+|(?<!\s)--|--(?![a-zA-Z0-9_])))\s*(?:{_EN_PRE_QUERY_ADV_STEP_PAT}|(?<![a-z0-9_])(?:but|however|yet|instead|rather)(?![a-z0-9_])\s+|(?:但(?:是)?|不过|然而|而是)\s*){{0,6}})"
    r"(?:record|log|dump)\b(?!\s+(?:of|in|on|from|for|to|into|as|at|by|with)\b)"
    r"\s+(?:them|it|this|that|these|those|(?:(?:the|a|an|all|any|each|every|its|our|their|new|missing|updated)\s+)?(?!__path_token__\b)[a-z0-9_.-]+(?:\s+(?!(?:in|into|to|as|on|and|or)\b)[a-z0-9_.-]+){0,4})"
    r"\s+(?:in|into|to|as)\s+"
    rf"(?:{_EN_RECORD_DEST_MOD_PAT}\s+){{0,3}}"
    rf"[`'\"(\[]*(?:__path_token__\b|{_EN_RECORD_DEST_NOUN_PAT}\b)",
    re.IGNORECASE,
)
_EN_OUTPUT_FILE_DEST_CLAUSE_RE = re.compile(
    rf"(?:^\s*(?:(?:please|kindly|just)\s+)*|(?:(?<![a-z0-9_])(?:and|or|but|however|yet|instead|rather|then|also)(?![a-z0-9_])|(?:并(?:且)?|同时|然后|再(?:去)?|接着|随后|但(?:是)?|不过|然而|而是)|[，,]|(?:\s+--?\s+|(?<!\s)--|--(?![a-zA-Z0-9_])))\s*(?:{_EN_PRE_QUERY_ADV_STEP_PAT}|(?<![a-z0-9_])(?:but|however|yet|instead|rather)(?![a-z0-9_])\s+|(?:但(?:是)?|不过|然而|而是)\s*){{0,6}})"
    r"(?:output|print)\b(?!\s+of\b)"
    r"(?:\s+(?:in|as)\s+[a-z0-9_+-]+(?:\s+format)?)?"
    r"(?:\s+(?:them|it|this|that|these|those|(?:(?:the|a|an|all|any|each|every|its|our|their|full|final|json|csv|markdown|summary)\s+){0,3}(?!__path_token__\b)[a-z0-9_.-]+(?:\s+(?!(?:into|to|onto|and|or)\b)[a-z0-9_.-]+){0,4}))?"
    r"(?:\s+(?:in|as)\s+[a-z0-9_+-]+(?:\s+format)?)?"
    rf"\s+(?:to|into|onto)\s+{_EN_NON_STDOUT_FILE_DEST_PAT}",
    re.IGNORECASE,
)
_EN_RECORD_STATIC_COMPOUND_HEAD_RE = re.compile(
    r"^\s+(?:files?|entries|entry|rows?|columns?|fields?|tables?|counts?|sizes?|types?|names?|keys?|values?|ids?|"
    r"levels?|lines?|messages?|streams?|buffers?|segments?|chunks?|blocks?|headers?|structures?|layouts?|"
    r"formats?|schemas?|status|states?|summary|summaries|details|history|histories|"
    r"metadata|indexes|indices|stats|statistics|metrics?)\s+in\s+(?!(?:a|an|new|output|target)\b)(?!__path_token__\b)",
    re.IGNORECASE,
)
_EN_RECORD_HEADING_STATIC_NP_RE = re.compile(
    r"^\s+(?:files?|entries|entry|rows?|columns?|fields?|tables?|counts?|sizes?|types?|names?|keys?|values?|ids?|"
    r"levels?|lines?|messages?|streams?|buffers?|segments?|chunks?|blocks?|headers?|structures?|layouts?|"
    r"formats?|schemas?|status|states?|summary|summaries|details|history|histories|"
    r"metadata|indexes|indices|stats|statistics|metrics?)\s+in\s+"
    r"(?!(?:a|an|the|this|that|these|those|our|its|your|my|their|local|remote|target|output|current|existing|new|temp|temporary)\b)"
    r"(?!__path_token__\b)[`'\"(\[]*(?:disk|disks|db|dbs|database|databases|sqlite|table|tables|"
    r"ledger|ledgers|store|stores|storage|journal|journals|outbox|inbox|log|logs)\b",
    re.IGNORECASE,
)
_EN_RECORD_STATIC_INSPECT_LEAD_RE = re.compile(
    rf"^\s*(?:{_EN_PRE_QUERY_ADV_STEP_PAT}){{0,8}}(?:check|checks|inspect|inspects|review|reviews|explain|explains|describe|describes|"
    r"analyze|analyses|analyse|summarize|summarises|summarise|compare|compares|audit|audits|show|shows|"
    r"verify|verifies|examine|examines|query|queries|read|reads|list|lists|count|counts|"
    r"find|finds|locate|locates|search|searches|trace|traces|investigate|investigates|diagnose|diagnoses|"
    r"confirm|confirms|clarify|clarifies|understand|understands|determine|determines|identify|identifies|"
    r"explore|explores|assess|assesses|evaluate|evaluates|view|views|display|displays|print|prints|"
    r"get|gets|fetch|fetches|diff|diffs|report|reports|observe|observes|"
    r"look\s+(?:at|into)|walk\s+(?:(?:me|us)\s+)?through|figure\s+out)\b",
    re.IGNORECASE,
)
_EN_RECORD_SHARED_DET_PREFIX_RE = re.compile(
    r"\b(?:the|this|that|these|those|our|its|your|my|their|a|an)"
    r"(?:\s+(?!(?:and|or|then)\b)[a-z0-9_/-]+){1,4}"
    r"(?:\s*,\s*(?:(?:the|this|that|these|those|our|its|your|my|their|a|an)\s+)?"
    r"(?!(?:and|or|then)\b)[a-z0-9_/-]+(?:\s+(?!(?:and|or|then)\b)[a-z0-9_/-]+){0,3})*(?:\s*,)?\s*$",
    re.IGNORECASE,
)
_EN_PARALLEL_NP_SLASH_PREFIX_RE = re.compile(
    rf"\b(?:the|this|that|these|those|our|its|your|my|their|a|an|of|for|in|on|about|{_EN_QUERY_MODIFIER_LEAD_PAT})"
    rf"\s+{_EN_SLASH_VERB_MOD_PAT}\s+{_EN_NP_MODIFIER_HEAD_NOUN_PAT}{_EN_OPT_NP_PREP_QUAL_PAT}"
    rf"(?:\s*,\s*(?:(?:the|this|that|our|its|a|an)\s+)?{_EN_SLASH_VERB_MOD_PAT}\s+{_EN_NP_MODIFIER_HEAD_NOUN_PAT}{_EN_OPT_NP_PREP_QUAL_PAT})*(?:\s*,)?\s*$",
    re.IGNORECASE,
)
_EN_PARALLEL_NP_EXPLAIN_PREFIX_RE = re.compile(
    rf"^\s*(?:{_EN_PRE_QUERY_ADV_STEP_PAT}){{0,8}}(?:explain|describe|summarize|summarise|compare|clarify|understand|walk\s+(?:(?:me|us)\s+)?through)\b[^\n;]*?"
    rf"\b{_EN_MUTATION_VERB_PAT}\s+{_EN_PURE_PROCESS_META_NOUN_PAT}{_EN_OPT_NP_PREP_QUAL_PAT}"
    rf"(?:\s*,\s*(?:(?:the|this|that|our|its|a|an)\s+)?{_EN_MUTATION_VERB_PAT}\s+{_EN_PURE_PROCESS_META_NOUN_PAT}{_EN_OPT_NP_PREP_QUAL_PAT})*(?:\s*,)?\s*$",
    re.IGNORECASE,
)
_EN_PARALLEL_NP_EXPLAIN_TAIL_RE = re.compile(
    rf"\b{_EN_MUTATION_VERB_PAT}\s+{_EN_PURE_PROCESS_META_NOUN_PAT}{_EN_OPT_NP_PREP_QUAL_PAT}"
    rf"(?:\s*,\s*(?:(?:the|this|that|our|its|a|an)\s+)?{_EN_MUTATION_VERB_PAT}\s+{_EN_PURE_PROCESS_META_NOUN_PAT}{_EN_OPT_NP_PREP_QUAL_PAT})*(?:\s*,)?\s*$",
    re.IGNORECASE,
)
_EN_PARALLEL_NP_SLASH_SUFFIX_RE = re.compile(
    rf"\s+{_EN_NP_MODIFIER_HEAD_NOUN_PAT}\b",
    re.IGNORECASE,
)
_EN_PARALLEL_NP_PURE_META_SUFFIX_RE = re.compile(
    rf"\s+{_EN_PURE_PROCESS_META_NOUN_PAT}\b",
    re.IGNORECASE,
)
_EN_COMMA_LIST_MODIFIER_SUFFIX_RE = re.compile(
    rf"(?:\s*,\s*(?:(?:and|or)\s+)?{_EN_MUTATION_VERB_PAT})+\s+{_EN_NP_MODIFIER_HEAD_NOUN_PAT}\b",
    re.IGNORECASE,
)
_EN_COORD_MODIFIER_HEAD_SUFFIX_RE = re.compile(
    rf"(?:(?:\s*,\s*(?:(?:and|or)\s+)?|\s+(?:and|or)\s+){_EN_MUTATION_VERB_PAT})*\s+{_EN_NP_MODIFIER_HEAD_NOUN_PAT}\b",
    re.IGNORECASE,
)
_EN_COORD_MODIFIER_OF_SUFFIX_RE = re.compile(
    rf"(?:(?:\s*,\s*(?:(?:and|or)\s+)?|\s+(?:and|or)\s+){_EN_MUTATION_VERB_PAT})*\s+of\b",
    re.IGNORECASE,
)
_EN_SENTENCE_MUTATION_RE = re.compile(
    rf"^\s*(?:(?:(?:{_ZH_POLITE_IMPERATIVE_QING_PAT}|帮我|麻烦|烦请|请帮我)\s*)|(?:can|could|would|will)\s+you\s+|(?:we\s+)?(?:need|want)\s+to\s+|let's\s+)?"
    rf"(?:{_EN_PRE_QUERY_ADV_STEP_PAT}){{0,10}}(?:{_EN_MUTATION_VERB_PAT}|{_EN_LIGHT_MUTATION_VP_PAT})"
    r"(?!\s+(?:history|logs?|records?|status|summary|report|details)(?:\s*$|[.!?,;]))"
    rf"|^\s*(?:would|do)\s+you\s+mind\s+(?!not\b)(?:{_EN_PRE_QUERY_ADV_STEP_PAT}){{0,4}}{_EN_POLITE_MIND_MUT_GERUND_PAT}\b",
    re.IGNORECASE,
)


def _zh_clause_has_imperative_mutation(clause_s: str) -> bool:
    if _ZH_INTERROGATIVE_CLAUSE_MARKER_RE.search(clause_s):
        return False
    starts_with_imp_mut = bool(
        re.search(
            rf"^\s*(?:(?:{_ZH_POLITE_IMPERATIVE_QING_PAT}|帮我|麻烦|烦请|{_ZH_IMPERATIVE_ADV_PAT})\s*)*(?:{_ZH_MUT_VERBS_GROUP_PAT}|(?:把|将|给)\S)",
            clause_s,
            re.IGNORECASE,
        )
    )
    if not starts_with_imp_mut and re.search(
        r"\S\s*(?:不可以|不能够|不应该|不能|不会|无法|没法|没办法|无从|难以|未能|未曾|尚未|还未|还没|还没有|并未|并没有|可以|能够|能|会|应该|可能|已经|已|曾|曾经)\s*",
        clause_s,
    ):
        return False
    if _ZH_KEEP_UNCHANGED_CLAUSE_FULL_RE.fullmatch(clause_s):
        return False
    if _ZH_RUNTIME_INSPECT_TOPIC_NP_RE.fullmatch(clause_s):
        return False
    zh_sc = _ZH_CHANGE_NOUN_PHRASE_RE.sub(" ", clause_s)
    zh_sc = _ZH_MIDCLAUSE_NEGATED_MUT_SPAN_RE.sub(" ", zh_sc)
    has_q_head = bool(_ZH_LEADING_CLAUSE_QUERY_RE.search(clause_s))
    if has_q_head and _ZH_HAS_MODIFIED_NP_CORE_VERB_RE.search(zh_sc):
        zh_sc = (
            _ZH_QUERY_OBJECT_MODIFIED_NP_RE.sub(" ", zh_sc)
            if "的" in zh_sc
            else _ZH_QUERY_OBJECT_BARE_VERB_NP_RE.sub(" ", zh_sc)
        )
    if _ZH_MUTATION_INTENT_VERB_RE.search(zh_sc):
        return True
    if not has_q_head and not _ZH_RUNTIME_BEHAVIOR_NP_RE.match(clause_s):
        if re.search(
            rf"^\s*(?:(?:{_ZH_POLITE_IMPERATIVE_QING_PAT}|帮我|麻烦|烦请|就)\s*)*"
            rf"(?:"
            rf"(?:{_ZH_STRICT_IMP_ADV_PAT}\s*)+(?:{_ZH_IMPERATIVE_ADV_PAT}\s*)*(?:持久化|恢复)(?!{_ZH_PERFECTIVE_ASP_PAT}|{_ZH_RESULTATIVE_COMPLEMENT_ONLY_PAT}\s*$)\S"
            rf"|(?:{_ZH_IMPERATIVE_ADV_PAT}\s*)*(?!{_ZH_STORAGE_PREP_DEST_PAT})(?:持久化|恢复)(?!{_ZH_PERFECTIVE_ASP_PAT}|{_ZH_RESULTATIVE_COMPLEMENT_ONLY_PAT}\s*$)\S"
            rf"|(?:{_ZH_IMPERATIVE_ADV_PAT}\s*)*(?:把|将)[^\s，,；;?？]{{1,24}}(?:持久化|恢复)"
            rf")",
            zh_sc,
        ):
            return True
    return False


def _split_zh_comma_clauses(seg_s: str) -> list[str]:
    """Merge comma-preceded ``并/并且/同时`` continuations ONLY onto inspection, ``如何/怎么``, or non-WH clauses."""
    raw_parts = [
        p.strip()
        for p in re.split(r"(?:[，,]+|\s+--?\s+|(?<!\s)--|--(?![a-zA-Z0-9_]))", seg_s)
        if p.strip()
    ]
    merged: list[str] = []
    for part in raw_parts:
        if merged and re.match(r"^(?:并(?:且)?|同时)\S", part):
            prev = merged[-1]
            can_merge = (
                bool(_ZH_INSPECT_IF_HEAD_RE.search(prev))
                or bool(re.search(r"^\s*(?:如何|怎么|怎样|该怎么|该如何)", prev))
                or (
                    not _ZH_UNCONDITIONAL_LEADING_Q_RE.search(prev)
                    and not _ZH_DIRECT_WH_CLAUSE_RE.search(prev)
                    and not _ZH_QUESTION_MARKED_LEADING_Q_RE.search(prev)
                )
            )
            if can_merge:
                merged[-1] = f"{prev} {part}"
                continue
        merged.append(part)
    return merged


def _has_zh_mutation_intent(text: str) -> bool:
    if not _HAS_CJK_RE.search(text):
        return False
    for match in re.finditer(r"[^。！？!?\n；;]+[。！？!?]?", text):
        raw_sent = match.group(0).strip()
        if not raw_sent:
            continue
        ends_with_q = raw_sent.endswith(("?", "？"))
        seg_s = raw_sent.rstrip("。！？!?").strip()
        if not seg_s:
            continue
        for c_part in _split_zh_comma_clauses(seg_s):
            has_zh_polite_req = bool(_ZH_POLITE_REQ_RE.search(c_part))
            if not has_zh_polite_req and (
                _ZH_UNCONDITIONAL_LEADING_Q_RE.search(c_part)
                or (ends_with_q and _ZH_QUESTION_MARKED_LEADING_Q_RE.search(c_part))
            ):
                continue
            if _ZH_EXPLANATORY_COMPLEMENT_RE.search(c_part):
                continue
            c_part_conj_clauses = [c.strip() for c in _ZH_CONJ_SPLIT_RE.split(c_part) if c.strip()]
            first_conj_clause = c_part_conj_clauses[0] if c_part_conj_clauses else ""
            c_part_first_has_state_q = _clause_is_zh_state_question_lead(first_conj_clause)
            if (
                ends_with_q
                and not has_zh_polite_req
                and not _ZH_INSPECT_IF_HEAD_RE.search(c_part)
                and not _ZH_SEQ_SPLIT_RE.search(c_part)
            ):
                has_multi_clause_imperative = False
                c_part_is_completed_aspect_q = bool(
                    re.search(
                        rf"(?:了|过(?!{_ZH_GUO_COMPOUND_SUFFIX_PAT}))(?:吗|呢|是吧)?\s*$",
                        c_part,
                    )
                )
                if len(c_part_conj_clauses) > 1 and not c_part_first_has_state_q:
                    if c_part_is_completed_aspect_q:
                        has_multi_clause_imperative = bool(
                            re.search(
                                rf"^\s*(?:{_ZH_IMPERATIVE_ADV_PAT}\s*)*(?:{_ZH_MUT_VERBS_GROUP_PAT}|(?:把|将|给)[^\n，,；;?？]{{1,20}}{_ZH_MUT_VERBS_GROUP_PAT})",
                                first_conj_clause,
                            )
                        )
                    else:
                        for cl_i in c_part_conj_clauses:
                            cl_stripped = re.sub(r"(?:吗|呢|是吧)\s*$", "", cl_i).strip()
                            if cl_stripped and _zh_clause_has_imperative_mutation(cl_stripped):
                                has_multi_clause_imperative = True
                                break
                elif len(c_part_conj_clauses) == 1 and c_part_is_completed_aspect_q and not c_part_first_has_state_q:
                    has_multi_clause_imperative = bool(
                        re.search(
                            rf"^\s*(?:{_ZH_IMPERATIVE_ADV_PAT}\s*)*(?:{_ZH_MUT_VERBS_GROUP_PAT}|(?:把|将|给)[^\n，,；;?？]{{1,20}}{_ZH_MUT_VERBS_GROUP_PAT})",
                            first_conj_clause,
                        )
                    )
                if (
                    _ZH_INTERROGATIVE_CLAUSE_MARKER_RE.search(first_conj_clause)
                    or re.search(r"(?<!请)(?:什么|哪些|哪个|谁|多少)", first_conj_clause)
                    or c_part_first_has_state_q
                    or (
                        (re.search(r"(?:吗|呢|是吧)\s*$", c_part) or c_part_is_completed_aspect_q)
                        and not has_multi_clause_imperative
                    )
                ):
                    continue
            if (
                not has_zh_polite_req
                and not _ZH_INSPECT_IF_HEAD_RE.search(c_part)
                and not _ZH_SEQ_SPLIT_RE.search(c_part)
                and _ZH_DIRECT_WH_CLAUSE_RE.search(c_part)
            ):
                continue
            # Preserve compound `恢复并` / `并持久化` and post-sequence `后恢复` / `后持久化` on non-interrogative clauses,
            # while exempting runtime-event behavior NPs such as `只看一下重启后恢复逻辑` / `查看崩溃后写入流程` (`SB-R44-P1-01`).
            c_part_has_query_head = bool(_ZH_LEADING_CLAUSE_QUERY_RE.search(c_part))
            c_part_is_only_look = bool(_ZH_ONLY_LOOK_HEAD_RE.search(c_part))
            seq_parts = _ZH_SEQ_SPLIT_RE.split(c_part)
            for seq_idx, seq_part in enumerate(seq_parts):
                sq = seq_part.strip()
                if not sq:
                    continue
                if (
                    seq_idx > 0
                    and c_part_has_query_head
                    and _ZH_RUNTIME_BEHAVIOR_NP_RE.match(sq)
                    and (c_part_is_only_look or _ZH_EVENT_TAIL_RE.search(seq_parts[seq_idx - 1]))
                ):
                    continue
                sq_clauses = [c.strip() for c in _ZH_CONJ_SPLIT_RE.split(sq) if c.strip()]
                sq_first_has_state_q = bool(sq_clauses and _clause_is_zh_state_question_lead(sq_clauses[0]))
                c_part_has_inspect_head = bool(_ZH_INSPECT_IF_HEAD_RE.search(c_part))
                sq_first_is_embedded_inspect_q = bool(
                    seq_idx == 0
                    and c_part_has_inspect_head
                    and sq_clauses
                    and _ZH_INTERROGATIVE_CLAUSE_MARKER_RE.search(sq_clauses[0])
                )
                for c_idx, clause in enumerate(_ZH_CONJ_SPLIT_RE.split(sq)):
                    c_s = clause.strip()
                    if has_zh_polite_req:
                        if seq_idx == 0 and c_idx == 0:
                            c_s = _ZH_LEADING_POLITE_MODAL_PREFIX_RE.sub("", c_s).strip()
                        c_s = re.sub(r"(?:(?:可以|行|好)?(?:吗|呢))\s*$", "", c_s).strip()
                    if not c_s or _ZH_INTERROGATIVE_CLAUSE_MARKER_RE.search(c_s) or _ZH_NEGATED_MUT_CLAUSE_RE.search(c_s):
                        continue
                    if c_idx > 0 and sq_first_is_embedded_inspect_q and not has_zh_polite_req:
                        c_s_core = re.sub(r"(?:吗|呢|是吧)\s*$", "", c_s).strip()
                        is_disposal_completed = bool(_ZH_DISPOSAL_COMPLETED_ASPECT_RE.search(c_s_core))
                        has_polite_or_adv_override = bool(
                            re.search(
                                rf"^\s*(?:{_ZH_POLITE_IMPERATIVE_QING_PAT}|帮我|麻烦|烦请|{_ZH_STRICT_IMP_ADV_PAT}\s*(?:{_ZH_MUT_VERBS_GROUP_PAT}|(?:把|将|给)\S))",
                                c_s_core,
                            )
                        )
                        has_disposal_imp = (
                            bool(re.search(r"^\s*(?:把|将|给)\S", c_s_core))
                            and not is_disposal_completed
                            and not (c_part_is_only_look and ends_with_q)
                        )
                        has_strict_imp_override = has_polite_or_adv_override or has_disposal_imp
                        if c_part_is_only_look and not has_strict_imp_override:
                            continue
                        if (
                            ends_with_q
                            and not has_strict_imp_override
                            and not re.search(r"(?:吗|呢)\s*$", c_s)
                            and re.search(r"(?:是否|是不是|有没有|有无)\s*(?:已经|已)", sq_clauses[0])
                            and not re.search(
                                r"(?:断开|断连|断网|宕机|崩溃|闪退|挂掉|丢失|漏发|卡死|卡住|报错|出错|异常|损坏|破损|失效|过期|超时|失败|中断|死锁)",
                                sq_clauses[0],
                            )
                            and re.search(r"^\s*恢复\S+", c_s_core)
                        ):
                            continue
                        has_explicit_imp_or_obj = bool(
                            has_strict_imp_override
                            or _ZH_TRANSITIVE_MUT_WITH_OBJ_RE.search(c_s_core)
                        )
                        if not has_explicit_imp_or_obj:
                            continue
                    if (
                        ends_with_q
                        and re.search(r"(?:吗|呢|是吧)\s*$|(?<!请)(?:什么|哪些|哪个|谁|多少)", c_s)
                        and not (has_zh_polite_req or _ZH_POLITE_REQ_RE.search(c_s))
                    ):
                        c_s_no_q_part = re.sub(r"(?:吗|呢)\s*$", "", c_s).strip()
                        allow_post_conj_imperative = (
                            (c_idx > 0 or seq_idx > 0)
                            and not _ZH_LEADING_CLAUSE_QUERY_RE.search(c_s)
                            and re.search(r"(?:吗|呢)\s*$", c_s)
                            and not re.search(
                                rf"(?:了|过(?!{_ZH_GUO_COMPOUND_SUFFIX_PAT}))(?:吗|呢)\s*$|(?<!请)(?:什么|哪些|哪个|谁|多少)",
                                c_s,
                            )
                            and (
                                has_zh_polite_req
                                or (not c_part_first_has_state_q and not sq_first_has_state_q)
                                or (
                                    c_part_has_inspect_head
                                    and bool(_ZH_TRANSITIVE_MUT_WITH_OBJ_RE.search(c_s_no_q_part))
                                )
                            )
                        )
                        if allow_post_conj_imperative:
                            c_s = c_s_no_q_part
                        else:
                            continue
                    if _ZH_KEEP_UNCHANGED_CLAUSE_FULL_RE.fullmatch(c_s):
                        continue
                    if _ZH_RUNTIME_INSPECT_TOPIC_NP_RE.fullmatch(c_s):
                        continue
                    zh_scrubbed = _ZH_CHANGE_NOUN_PHRASE_RE.sub(" ", c_s)
                    zh_scrubbed = _ZH_MIDCLAUSE_NEGATED_MUT_SPAN_RE.sub(" ", zh_scrubbed)
                    has_clause_query_head = bool(_ZH_LEADING_CLAUSE_QUERY_RE.search(c_s))
                    if has_clause_query_head and _ZH_HAS_MODIFIED_NP_CORE_VERB_RE.search(zh_scrubbed):
                        zh_scrubbed = (
                            _ZH_QUERY_OBJECT_MODIFIED_NP_RE.sub(" ", zh_scrubbed)
                            if "的" in zh_scrubbed
                            else _ZH_QUERY_OBJECT_BARE_VERB_NP_RE.sub(" ", zh_scrubbed)
                        )
                    if not has_clause_query_head and not _ZH_RUNTIME_BEHAVIOR_NP_RE.match(c_s):
                        _zh_non_noun_after_rec_pat = (
                            r"(?:机制|逻辑|流程|策略|原理|规则|路径|链路|过程|方式|方法|模式|结构|设计|行为|表现|"
                            r"记录|历史|日志|情况|状态|列表|详情|摘要|原因|时间|次数|数量|信息|结果|对比|差异|内容|方案|建议|步骤|思路|位置|格式|地址)"
                        )
                        if ((seq_idx > 0 and c_idx == 0) or c_idx > 0) and re.search(
                            rf"^\s*(?:(?:{_ZH_POLITE_IMPERATIVE_QING_PAT}|帮我|麻烦|烦请|就|{_ZH_IMPERATIVE_ADV_PAT})\s*)*(?:(?:持久化|恢复)(?!{_ZH_PERFECTIVE_ASP_PAT}|{_zh_non_noun_after_rec_pat})|(?:把|将)[^\s，,；;?？]{{1,24}}(?:持久化|恢复)(?!{_ZH_PERFECTIVE_ASP_PAT}))",
                            zh_scrubbed,
                        ):
                            return True
                        if seq_idx == 0 and c_idx == 0 and re.search(
                            rf"^\s*(?:(?:{_ZH_POLITE_IMPERATIVE_QING_PAT}|帮我|麻烦|烦请|就)\s*)*"
                            rf"(?:"
                            rf"(?:{_ZH_STRICT_IMP_ADV_PAT}\s*)+(?:{_ZH_IMPERATIVE_ADV_PAT}\s*)*(?:持久化|恢复)(?!{_ZH_PERFECTIVE_ASP_PAT}|{_zh_non_noun_after_rec_pat}|{_ZH_RESULTATIVE_COMPLEMENT_ONLY_PAT}\s*$)\S"
                            rf"|(?:{_ZH_IMPERATIVE_ADV_PAT}\s*)*(?!{_ZH_STORAGE_PREP_DEST_PAT})(?:持久化|恢复)(?!{_ZH_PERFECTIVE_ASP_PAT}|{_zh_non_noun_after_rec_pat}|{_ZH_RESULTATIVE_COMPLEMENT_ONLY_PAT}\s*$)\S"
                            rf"|(?:{_ZH_IMPERATIVE_ADV_PAT}\s*)*(?:把|将)[^\s，,；;?？]{{1,24}}(?:持久化|恢复)"
                            rf")",
                            zh_scrubbed,
                        ):
                            return True
                    if _ZH_MUTATION_INTENT_VERB_RE.search(zh_scrubbed):
                        return True
    return False


def _scrub_non_verb_paths(text: str) -> str:
    def _quoted_repl(m: re.Match[str]) -> str:
        raw_inner = m.group(0)[1:-1].strip()
        if not raw_inner:
            return m.group(0)
        q_stripped = raw_inner.rstrip(".")
        q_trailing_dots = (len(raw_inner) - len(q_stripped)) if q_stripped else 0
        inner = q_stripped if q_trailing_dots else raw_inner
        if _PURE_SLASH_VERBS_RE.fullmatch(inner):
            return inner
        has_ext = bool(_QUOTED_EXT_END_RE.search(inner))
        has_slash = ("/" in inner) or ("\\" in inner)
        if not (has_ext or has_slash):
            return m.group(0)
        prefix_before_quote = text[: m.start()]
        is_clause_initial_quote = bool(
            re.search(
                r"(?:^|[,;，；:：。！？!?\n]|\b(?:and|or|then)\b|(?:并且|(?<![合归兼吞])并|然后|再去|同时))\s*$",
                prefix_before_quote,
                re.IGNORECASE,
            )
        )
        if is_clause_initial_quote and re.search(
            rf"^\s*(?:(?:please|kindly|just|请(?!问|教)|帮我|麻烦|烦请)\s*)?(?:{_EN_MUTATION_VERB_PAT}\s+\S|{_ZH_MUT_VERBS_GROUP_PAT}\S)",
            raw_inner,
            re.IGNORECASE,
        ):
            return f" {raw_inner} "
        # Never swallow a quoted multi-word prose sentence containing an imperative coordination
        # (e.g. `"Inspect logs and update score.py"`), while scrubbing quoted paths with spaces or `'and'` (`"src/foo and bar.py:42"`)!
        first_space = inner.find(" ")
        first_slash = min([i for i in (inner.find("/"), inner.find("\\")) if i >= 0], default=-1)
        has_leading_path_prefix = (
            inner.startswith(("./", "../", "/", "~/", ".\\", "..\\"))
            or bool(re.match(r"^[A-Za-z]:[/\\]", inner))
            or (first_slash > 0 and (first_space < 0 or first_slash < first_space))
        )
        if not has_leading_path_prefix:
            if len(inner.split()) > 4 and not has_slash:
                return m.group(0)
            if re.search(
                rf"\b(?:and|or|then)\s+(?:(?:please|also|then|just)\s+)*{_EN_MUTATION_VERB_PAT}\s+\S|"
                rf"(?:并且|(?<![合归兼吞])并(?![发行集列])|(?<=[集聚结配符拟耦契吻混组综融闭整磨回场联]合)并(?![发行集列])|然后|再去|同时)\s*{_ZH_MUT_VERBS_GROUP_PAT}",
                raw_inner,
                re.IGNORECASE,
            ):
                return m.group(0)
        if q_trailing_dots:
            return " __path_token__" + ("." * q_trailing_dots) + " "
        return " __path_token__ "

    def _repl(m: re.Match[str]) -> str:
        tok = m.group(0)
        if _PURE_SLASH_VERBS_RE.fullmatch(tok):
            return tok
        trailing_dots = len(tok) - len(tok.rstrip("."))
        if trailing_dots:
            return " __path_token__" + ("." * trailing_dots) + " "
        return " __path_token__ "

    pre_quoted = _QUOTED_SPAN_RE.sub(_quoted_repl, text)
    scrubbed = _PATH_OR_EXT_TOKEN_RE.sub(_repl, pre_quoted)
    return re.sub(r"[`'\"]\s*(__path_token__\.*)\s*[`'\"]", r" \1 ", scrubbed)


_EN_INTERROG_MODAL_IMP_ADV_PAT = (
    rf"(?:{_EN_PRE_QUERY_ADV_STEP_PAT}|(?:go\s+ahead\s+and|help(?:\s+(?:me|us))?(?:\s+to)?)\s+)"
)
_EN_INTERROGATIVE_POLITE_OR_PLEASE_MUT_TAIL_RE = re.compile(
    rf"(?:"
    rf"(?:[,，]\s*(?:(?:and|so|then|also)\s+)?|\b(?:and|so)\s+)(?:can|could|would|will)\s+you\s+{_EN_INTERROG_MODAL_IMP_ADV_PAT}{{0,6}}(?:{_EN_MUTATION_VERB_PAT}|{_EN_LIGHT_MUTATION_VP_PAT})"
    rf"|(?:[,，]\s*(?:(?:and|so|then|also)\s+)?|\b(?:and|so)\s+)(?:would|do)\s+you\s+mind\s+(?!not\b)(?:{_EN_PRE_QUERY_ADV_STEP_PAT}){{0,4}}{_EN_POLITE_MIND_MUT_GERUND_PAT}\b"
    rf"|[,，]\s*(?:(?:and|so|then)\s+)?(?:please|kindly|go\s+ahead\s+and)\s+{_EN_INTERROG_MODAL_IMP_ADV_PAT}{{0,6}}(?:{_EN_MUTATION_VERB_PAT}|{_EN_LIGHT_MUTATION_VP_PAT})"
    r")",
    re.IGNORECASE,
)
_EN_INDIRECT_INTERROGATIVE_LEAD_RE = re.compile(
    r"^\s*(?:"
    r"(?:(?:do|would)\s+you\s+(?:have\s+|know\s+))?any\s+(?:ideas?|clues?|thoughts?|sense|theories|theory|hunches?|insights?)\b"
    r"|(?:do\s+you\s+know|(?:can|could|would)\s+you\s+(?:explain|tell\s+(?:me|us)|clarify|confirm|walk\s+(?:(?:me|us)\s+)?through|suggest|propose|recommend|outline|advise)|(?:i'm\s+|i\s+am\s+|we're\s+|we\s+are\s+|just\s+)?(?:wondering|curious))\b"
    r"|(?:why|what|where|when|how)\s+(?:is|are|was|were)\b"
    r")",
    re.IGNORECASE,
)
_EN_INDIRECT_INTERROGATIVE_BARE_IMP_TAIL_RE = re.compile(
    rf"[,，]\s*(?:and(?:\s+then)?|then)\s+{_EN_INTERROG_MODAL_IMP_ADV_PAT}{{0,4}}(?:{_EN_MUTATION_VERB_PAT}|{_EN_LIGHT_MUTATION_VP_PAT})\s+(?!not\b)\S",
    re.IGNORECASE,
)
_EN_WH_INTERROGATIVE_REMEDIATION_IMP_TAIL_RE = re.compile(
    rf"[,，]\s*(?:"
    rf"(?:and\s+then|then)\s+{_EN_INTERROG_MODAL_IMP_ADV_PAT}{{0,4}}(?:{_EN_MUTATION_VERB_PAT}|{_EN_LIGHT_MUTATION_VP_PAT})"
    rf"|and\s+{_EN_INTERROG_MODAL_IMP_ADV_PAT}{{0,4}}(?:fix|patch|repair|resolve|refactor|implement|rewrite|restore)\b"
    rf")\s+(?!not\b)\S",
    re.IGNORECASE,
)
_EN_DELIBERATIVE_MODAL_SUBJ_RE = re.compile(
    r"\b(?:how\s+to|(?:should|can|could|would|will|may|might|do|does|did)\s+(?:we|i|they))\b",
    re.IGNORECASE,
)
_LEADING_BRACKET_MODE_TAG_RE = re.compile(
    r"^\s*(?:\[\s*(?:只读模式|(?:read[\s-]?only|readonly)\s+mode)\s*\]|【\s*只读模式\s*】|\(\s*(?:只读模式|(?:read[\s-]?only|readonly)\s+mode)\s*\)|（\s*只读模式\s*）)\s*",
    re.IGNORECASE,
)
_EN_NEG_ENUM_OBJ_PAT = (
    r"(?:\s+(?!(?:and|or|nor|but|instead|rather|however|then|now|please)\b)"
    r"(?:(?!\s+(?:or|nor)\b|\b(?:but|instead|rather|however|then)\b)[^,;\n])++)"
    r"?+"
)
_EN_NEG_ENUM_VERB_PAT = (
    rf"(?:{_EN_MUTATION_VERB_PAT}|{_EN_LIGHT_MUTATION_VP_PAT}|{_EN_BLANKET_MUT_VERB_PAT}"
    r"|\b(?:touch|alter|tamper|mess|drop|flush|reset|wipe|purge|erase|clean|move|rename|copy|replace|push|pull|stage|stash|merge|rebase|revert|checkout)\b)"
)
_EN_NEG_ENUM_STARTS_WITH_VERB_RE = re.compile(
    rf"\s*{_EN_NEG_ENUM_VERB_PAT}\b",
    re.IGNORECASE,
)
_EN_NEG_ENUM_BARE_VERB_ONLY_RE = re.compile(
    rf"\s*{_EN_NEG_ENUM_VERB_PAT}\s*",
    re.IGNORECASE,
)
_EN_NEG_ENUM_OR_NOR_CHECK_RE = re.compile(r"\b(?:or|nor)\b", re.IGNORECASE)
_EN_NEG_ENUM_TAIL_RE = re.compile(
    rf"(?P<head_tail>{_EN_NEG_ENUM_OBJ_PAT}"
    rf"(?:(?!\s*,\s*(?:or|nor)\b)\s*,\s*(?>{_EN_NEG_ENUM_VERB_PAT}\b){_EN_NEG_ENUM_OBJ_PAT})*+)"
    r"(?P<or_sep>\s*(?:,\s*|\s+)(?:or|nor)\s+)"
    rf"(?P<v3_verb>(?>{_EN_NEG_ENUM_VERB_PAT}))\b"
    r"(?P<post_v3>(?:(?![;:\n]|[，,]\s*(?:but|however|yet|instead|rather|except|unless|and|then)\b|\b(?:but|however|yet|instead|rather|except|unless|then)\b|(?:\s+--?\s+|(?<!\s)--|--(?![a-zA-Z0-9_]))).)*)",
    re.IGNORECASE,
)


_EN_EXPLANATORY_OVERRIDE_STRONG_RE = re.compile(
    rf"(?:\b(?:but|however|yet|instead|rather|please|kindly|(?:can|could|would|will)\s+you|(?:would|do)\s+you\s+mind|go\s+ahead\s+and)\b|{_ZH_POLITE_IMPERATIVE_QING_PAT}|帮我|麻烦|烦请|但(?:是)?|不过|然而|而是)",
    re.IGNORECASE,
)
_EN_EXPLANATORY_OVERRIDE_CLAUSE_SEQ_RE = re.compile(
    r"(?:\b(?:then|also|now|immediately|directly)\b|然后|再去|再|接着|随后)",
    re.IGNORECASE,
)


_EN_BARE_CONTRASTED_GIT_FLAGS_TOPIC_RE = re.compile(
    r"^\s*[`'\"]?git\s+(?P<subcmd1>reset|merge|rebase|diff|log|checkout|switch|restore|clean|revert|stash|push|pull|fetch|branch|tag|commit|add|rm|mv|status|show)\s+"
    r"(?P<flag1>--?[A-Za-z0-9][A-Za-z0-9-]*)[`'\"]?\s+"
    r"(?:and|or|vs\.?|versus)\s+"
    r"[`'\"]?git\s+(?P<subcmd2>[A-Za-z][A-Za-z0-9-]*)\s+"
    r"(?P<flag2>--?[A-Za-z0-9][A-Za-z0-9-]*)[`'\"]?\s*[.?!。？！]*\s*$",
    re.IGNORECASE,
)


def _is_bare_contrasted_git_flag_topic(text: str) -> bool:
    m_bg = _EN_BARE_CONTRASTED_GIT_FLAGS_TOPIC_RE.match(text)
    if m_bg is None:
        return False
    if m_bg.group("subcmd1").lower() != m_bg.group("subcmd2").lower():
        return False
    f1, f2 = m_bg.group("flag1"), m_bg.group("flag2")
    if f1.startswith("--") and f2.startswith("--"):
        return f1.lower() != f2.lower()
    return f1 != f2


def _clause_overrides_explanatory_prefix(
    matched_clause_head: str, *, preceded_by_punct: bool = False
) -> bool:
    if _EN_EXPLANATORY_OVERRIDE_STRONG_RE.search(matched_clause_head) is not None:
        return True
    tok_l = matched_clause_head.lstrip()
    if (
        preceded_by_punct or tok_l.startswith((",", "，", "-"))
    ) and _EN_EXPLANATORY_OVERRIDE_CLAUSE_SEQ_RE.search(tok_l) is not None:
        return True
    return False


_EN_MIN_TO_SPACE_RE = re.compile(r"\bto\s", re.IGNORECASE)
_EN_MIN_NEEDS_TO_SPACE_RE = re.compile(r"\bneeds?\s+to\s", re.IGNORECASE)
_EN_MIN_EXP_TO_VERB_RE = re.compile(r"\bto\s+(?:[a-z]+ly\s+)*[a-z]", re.IGNORECASE)
_EN_WHAT_WHICH_WORD_RE = re.compile(r"\b(?:what|which)\b", re.IGNORECASE)
_EN_EXP_TO_COORD_SPAN_RE = re.compile(
    r"(?:,\s*(?:(?:and|or)\s+)?|\b(?:and|or)\s+)(?:(?:then|also|[a-z]+ly)\s+)*",
    re.IGNORECASE,
)
_EN_IMMEDIATE_NEG_OPT_WS_END_RE = re.compile(
    r"\b(?:do[\s-]+not|don't|must[\s-]+not|mustn't|should[\s-]+not|shouldn't|will[\s-]+not|won't|never|cannot|can't)\s*$",
    re.IGNORECASE,
)
_EN_IMMEDIATE_NEG_REQ_WS_END_RE = re.compile(
    r"\b(?:do[\s-]+not|don't|must[\s-]+not|mustn't|should[\s-]+not|shouldn't|will[\s-]+not|won't|never|cannot|can't)\s+$",
    re.IGNORECASE,
)
_EN_COORD_NEG_LEAD_RE = re.compile(
    r"(?:^|[,;]\s*(?:(?:and|or|nor|but|so|yet)\s+)?|\b(?:and|or|nor|but)\s+)\s*"
    r"(?:(?:please|kindly|strictly|just|always)(?:,\s*|\s+))*"
    r"(?:do[\s-]+not|don't|must[\s-]+not|mustn't|should[\s-]+not|shouldn't|will[\s-]+not|won't|never|cannot|can't)\b",
    re.IGNORECASE,
)
_EN_COORD_NEG_SPAN_BREAK_RE = re.compile(
    r"(?:;|(?:\s+--?\s+|(?<!\s)--|--(?![a-zA-Z0-9_]))|[，,]\s*(?:and\s+then|then|but|instead|rather|please|now)\b|\b(?:but|instead|rather|however|then)\b)",
    re.IGNORECASE,
)
_EN_COORD_NEG_AFFIRM_READ_CLOSE_RE = re.compile(
    rf"\band\s+(?:(?:just|only|simply|merely|first|please|kindly)\s+)*(?:{_EN_COORD_AFFIRM_READ_VERB_PAT}|tell|inform|notify|answer)\b",
    re.IGNORECASE,
)
_EN_COORD_NEG_BLANKET_OBJ_RE = re.compile(
    rf"(?:{_EN_BLANKET_PROHIB_COORD_CORE_PAT}|\bdisk\b)",
    re.IGNORECASE,
)
_EN_CLAUSE_SEQ_OR_ADV_RE = re.compile(
    rf"(?:\b(?:but|however|yet|instead|rather|then|also|please|just|now|first|again|today|here)\b|{_ZH_POLITE_IMPERATIVE_QING_PAT}|帮我|麻烦|烦请|然后|再去|再|接着|随后|但(?:是)?|不过|然而|而是)",
    re.IGNORECASE,
)
_EN_COORD_SEQ_OR_IMP_ADV_RE = re.compile(
    rf"(?:\b(?:but|however|yet|instead|rather|then|also|please|just|now|first|again|today|here|(?:can|could|would|will)\s+you|(?:would|do)\s+you\s+mind|go\s+ahead\s+and)\b|{_ZH_POLITE_IMPERATIVE_QING_PAT}|帮我|麻烦|烦请|然后|再去|再|接着|随后|但(?:是)?|不过|然而|而是)",
    re.IGNORECASE,
)
_EN_GIT_CMP_ARG_TOK_PAT = (
    rf"(?!(?:and|or|nor|but|then|also|please|if|when|while|where|why|how|what|which|whether|vs|versus|{_EN_GIT_META_FINITE_PRED_PAT})\b)"
    r"(?:__path_token__\b|--?[a-z0-9][a-z0-9_./:=~^-]*|[`'\"]?[a-z0-9_~^@][a-z0-9_./@:~^+-]*[`'\"]?)"
)
_EN_GIT_CMP_GOV_PREFIX_RE = re.compile(
    rf"\b(?:between|difference|comparison|distinction|compare|comparing|vs\.?|versus)\b"
    rf"(?:(?!(?:and|or|then|but|{_EN_GIT_META_FINITE_PRED_PAT})\b)[^,;]){{0,48}}?"
    rf"\bgit\s+[a-z][a-z0-9-]*(?:\s+{_EN_GIT_CMP_ARG_TOK_PAT}){{0,4}}\s*$",
    re.IGNORECASE,
)
_EN_GIT_WH_SHARED_PRED_PREFIX_RE = re.compile(
    rf"\b(?:how|why|whether|when|what|which)\b"
    rf"(?:(?!(?:and|or|then|but|{_EN_GIT_META_FINITE_PRED_PAT})\b)[^,;]){{0,48}}?"
    rf"\bgit\s+[a-z][a-z0-9-]*(?:\s+{_EN_GIT_CMP_ARG_TOK_PAT}){{0,4}}\s*$",
    re.IGNORECASE,
)
_EN_GIT_WH_SHARED_PRED_SUFFIX_RE = re.compile(
    rf"(?:\s+{_EN_GIT_CMP_ARG_TOK_PAT}){{0,4}}\s+{_EN_GIT_META_FINITE_PRED_PAT}\b",
    re.IGNORECASE,
)
_EN_GIT_AND_OR_SUBCMD_HEAD_RE = re.compile(
    r"^(?:and|or)\s+git\s+[a-z][a-z0-9-]*\b",
    re.IGNORECASE,
)


class _SentPrefixIndex:
    """Lazy O(N) sentence index answering all prefix/negation/explanatory queries in O(log N) / O(1)."""

    def __init__(self, text: str) -> None:
        self.text = text
        n = len(text)
        self._ws_run_starts: list[int] = []
        self._ws_run_ends: list[int] = []
        for mws in re.finditer(r"\s{2,}", text):
            self._ws_run_starts.append(mws.start())
            self._ws_run_ends.append(mws.end())

        m_pe = _EN_PURE_EXPLAIN_SENTENCE_RE.search(text)
        self.is_pure_explain_sent = m_pe is not None
        self.pure_explain_lead_end = m_pe.end() if m_pe is not None else 0
        self._is_static_inspect_sent: bool | None = None
        self.has_cjk = _HAS_CJK_RE.search(text) is not None

        seg_starts = [0]
        seg_ends: list[int] = []
        for ms in re.finditer(r"[\n;]", text):
            seg_ends.append(ms.start())
            seg_starts.append(ms.end())
        seg_ends.append(n)
        self.seg_starts = seg_starts
        self.seg_ends = seg_ends

        self.comma_positions = [mc.start() for mc in re.finditer(r",", text)]
        self.comma_ends = [p + 1 for p in self.comma_positions]
        self.zh_comma_ends = [mzc.end() for mzc in re.finditer(r"[，,]", text)] if self.has_cjk else []

        self._exp_ready = False
        self._exp_to_ready = False
        self._ind_ready = False
        self._neg_ready = False

    def prev_nonws_at(self, pos: int) -> int:
        if pos <= 0:
            return -1
        text = self.text
        if not text[pos - 1].isspace():
            return pos - 1
        if pos >= 2 and not text[pos - 2].isspace():
            return pos - 2
        i_r = bisect.bisect_right(self._ws_run_starts, pos - 1) - 1
        if i_r >= 0 and self._ws_run_ends[i_r] >= pos:
            return self._ws_run_starts[i_r] - 1
        p = pos - 1
        while p >= 0 and text[p].isspace():
            p -= 1
        return p

    @property
    def is_static_inspect_sent(self) -> bool:
        if self._is_static_inspect_sent is None:
            self._is_static_inspect_sent = _EN_RECORD_STATIC_INSPECT_LEAD_RE.search(self.text) is not None
        return self._is_static_inspect_sent

    def _ensure_exp(self) -> None:
        if self._exp_ready:
            return
        self._exp_ready = True
        text = self.text
        self.to_starts = []
        self.to_min_ends = []
        for mt in _EN_MIN_TO_SPACE_RE.finditer(text):
            self.to_starts.append(mt.start())
            self.to_min_ends.append(mt.end())
        self.nt_starts = []
        self.nt_min_ends = []
        for mnt in _EN_MIN_NEEDS_TO_SPACE_RE.finditer(text):
            self.nt_starts.append(mnt.start())
            self.nt_min_ends.append(mnt.end())
        num_segs = len(self.seg_starts)
        self.first_exp_head_end = [None] * num_segs
        self.first_if_whether_end = [None] * num_segs
        self.prefix_seg_exp_ok = [False] * (num_segs + 1)
        running_exp_ok = False
        for s_i in range(num_segs):
            self.prefix_seg_exp_ok[s_i] = running_exp_ok
            ss = self.seg_starts[s_i]
            se = self.seg_ends[s_i]
            m_eh = _EN_EXPLANATORY_HEAD_ONLY_RE.search(text, ss, se)
            if m_eh is not None:
                self.first_exp_head_end[s_i] = m_eh.end()
            m_iw = _EN_IF_WHETHER_ONLY_RE.search(text, ss, se)
            if m_iw is not None:
                self.first_if_whether_end[s_i] = m_iw.end()
            if not running_exp_ok and se > ss and self._seg_explanatory_at(s_i, se):
                running_exp_ok = True
        self.prefix_seg_exp_ok[num_segs] = running_exp_ok

    def _ensure_exp_to(self) -> None:
        if self._exp_to_ready:
            return
        self._ensure_exp()
        self._exp_to_ready = True
        text = self.text
        self.to_verb_starts = []
        self.to_verb_min_ends = []
        for mtv in _EN_MIN_EXP_TO_VERB_RE.finditer(text):
            self.to_verb_starts.append(mtv.start())
            self.to_verb_min_ends.append(mtv.end())
        self.needs_word_starts = []
        self.needs_word_ends = []
        for mnw in _EN_NEEDS_WORD_ONLY_RE.finditer(text):
            self.needs_word_starts.append(mnw.start())
            self.needs_word_ends.append(mnw.end())
        self.ww_starts = []
        self.ww_ends = []
        for mww in _EN_WHAT_WHICH_WORD_RE.finditer(text):
            self.ww_starts.append(mww.start())
            self.ww_ends.append(mww.end())
        self.coord_span_start_by_end: dict[int, int] = {}
        for s_i in range(len(self.seg_starts)):
            for mcs in _EN_EXP_TO_COORD_SPAN_RE.finditer(text, self.seg_starts[s_i], self.seg_ends[s_i]):
                self.coord_span_start_by_end[mcs.end()] = mcs.start()

    def _ensure_ind(self) -> None:
        if self._ind_ready:
            return
        self._ind_ready = True
        text = self.text
        m_ind = _EN_INDIRECT_EXPLAIN_LEAD_RE.match(text)
        self.ind_lead_end: int | None = m_ind.end() if m_ind is not None else None
        self.ind_nl_semi_pos = self.seg_ends[0]
        self.ind_commas: list[int] = []
        self.ind_hw_ends: list[int] = []
        self.ind_first_chunk_ok = False
        self.ind_first_bad_comma_seg = 10**9
        if self.ind_lead_end is not None:
            le = self.ind_lead_end
            c_idx0 = bisect.bisect_left(self.comma_positions, le)
            self.ind_commas = [cp for cp in self.comma_positions[c_idx0:] if cp < self.ind_nl_semi_pos]
            first_c_end = self.ind_commas[0] if self.ind_commas else self.ind_nl_semi_pos
            self.ind_hw_ends = [
                mhw.end() for mhw in _EN_INDIRECT_HOW_WHETHER_SUBJ_RE.finditer(text, le, first_c_end)
            ]
            if self.ind_commas:
                eff_c0 = self.ind_commas[0]
                while eff_c0 > le and text[eff_c0 - 1].isspace():
                    eff_c0 -= 1
                for hwe in self.ind_hw_ends:
                    hs = hwe
                    while hs < eff_c0 and text[hs].isspace():
                        hs += 1
                    if 0 < eff_c0 - hs <= 450 and _EN_INDIRECT_SINGLE_VP_FULL_RE.fullmatch(text, hs, eff_c0) is not None:
                        self.ind_first_chunk_ok = True
                        break
                for j_c in range(1, len(self.ind_commas)):
                    cs = self.ind_commas[j_c - 1] + 1
                    ce = self.ind_commas[j_c]
                    while cs < ce and text[cs].isspace():
                        cs += 1
                    while ce > cs and text[ce - 1].isspace():
                        ce -= 1
                    if ce <= cs or (ce - cs) > 450 or _EN_INDIRECT_SINGLE_VP_FULL_RE.fullmatch(text, cs, ce) is None:
                        self.ind_first_bad_comma_seg = j_c
                        break

    def _ensure_neg(self) -> None:
        if self._neg_ready:
            return
        self._neg_ready = True
        text = self.text
        self.neg_lead_starts: list[int] = []
        self.neg_lead_ends: list[int] = []
        for mnl in _EN_COORD_NEG_LEAD_RE.finditer(text):
            self.neg_lead_starts.append(mnl.start())
            self.neg_lead_ends.append(mnl.end())
        self.neg_break_starts: list[int] = []
        self.neg_break_ends: list[int] = []
        self.neg_affirm_starts: list[int] = []
        self.neg_affirm_ends: list[int] = []
        self.neg_blanket_starts: list[int] = []
        self.neg_blanket_ends: list[int] = []
        self.last_or_nor_start = -1
        if not self.neg_lead_ends:
            return
        for mnb in _EN_COORD_NEG_SPAN_BREAK_RE.finditer(text):
            self.neg_break_starts.append(mnb.start())
            self.neg_break_ends.append(mnb.end())
        for mna in _EN_COORD_NEG_AFFIRM_READ_CLOSE_RE.finditer(text):
            self.neg_affirm_starts.append(mna.start())
            self.neg_affirm_ends.append(mna.end())
        for mnbo in _EN_COORD_NEG_BLANKET_OBJ_RE.finditer(text):
            self.neg_blanket_starts.append(mnbo.start())
            self.neg_blanket_ends.append(mnbo.end())
        last_on = -1
        for mon in _EN_NEG_ENUM_OR_NOR_CHECK_RE.finditer(text):
            last_on = mon.start()
        self.last_or_nor_start = last_on

    def _seg_explanatory_at(self, seg_idx: int, pos: int) -> bool:
        ss = self.seg_starts[seg_idx]
        i_to = bisect.bisect_right(self.to_min_ends, pos) - 1
        if i_to >= 0 and self.to_starts[i_to] >= ss:
            last_to_s = self.to_starts[i_to]
            eh_end = self.first_exp_head_end[seg_idx]
            if eh_end is not None and eh_end <= last_to_s:
                return True
            i_nt = bisect.bisect_right(self.nt_min_ends, pos) - 1
            if i_nt >= 0 and self.nt_starts[i_nt] >= ss:
                iw_end = self.first_if_whether_end[seg_idx]
                if iw_end is not None and iw_end <= self.nt_starts[i_nt]:
                    return True
        return False

    def explanatory_clause_at(self, pos: int) -> bool:
        if pos <= 0:
            return False
        self._ensure_exp()
        seg_idx = bisect.bisect_right(self.seg_starts, pos) - 1
        if self.prefix_seg_exp_ok[seg_idx]:
            return True
        return self._seg_explanatory_at(seg_idx, pos)

    def explanatory_to_prefix_at(self, pos: int) -> bool:
        if pos <= 0:
            return False
        self._ensure_exp_to()
        seg_idx = bisect.bisect_right(self.seg_starts, pos) - 1
        ss = self.seg_starts[seg_idx]
        nw = self.prev_nonws_at(pos)
        if nw < ss:
            return False
        win_s = max(ss, nw - 96)
        while win_s > ss and not self.text[win_s - 1].isspace() and self.text[win_s - 1] not in ",;()[]":
            win_s -= 1
        tail_win = self.text[win_s : nw + 1] + (" " if nw + 1 < pos else "")
        if _EN_EXP_TO_DIRECT_END_RE.search(tail_win) is not None:
            return True
        if nw + 1 < pos:
            i_cm = bisect.bisect_right(self.comma_ends, pos) - 1
            lc_s = max(ss, self.comma_ends[i_cm] if i_cm >= 0 else ss)
            i_ww = bisect.bisect_left(self.ww_starts, lc_s)
            if i_ww < len(self.ww_starts) and self.ww_ends[i_ww] <= nw + 1:
                return True
        m_mod = _EN_EXP_TO_MODAL_END_RE.search(tail_win)
        if m_mod is not None:
            mod_abs_s = win_s + m_mod.start()
            eh_end = self.first_exp_head_end[seg_idx]
            iw_end = self.first_if_whether_end[seg_idx]
            if (eh_end is not None and eh_end <= mod_abs_s) or (iw_end is not None and iw_end <= mod_abs_s):
                return True
        coord_abs_s = self.coord_span_start_by_end.get(pos)
        if coord_abs_s is not None and coord_abs_s >= ss:
            i_tv = bisect.bisect_right(self.to_verb_min_ends, coord_abs_s) - 1
            if i_tv >= 0 and self.to_verb_starts[i_tv] >= ss:
                tv_s = self.to_verb_starts[i_tv]
                eh_end = self.first_exp_head_end[seg_idx]
                if eh_end is not None and eh_end <= tv_s:
                    return True
                i_nw = bisect.bisect_right(self.needs_word_ends, tv_s) - 1
                if i_nw >= 0 and self.needs_word_starts[i_nw] >= ss:
                    iw_end = self.first_if_whether_end[seg_idx]
                    if iw_end is not None and iw_end <= self.needs_word_starts[i_nw]:
                        return True
        return False

    def embedded_indirect_at(self, pos: int) -> bool:
        self._ensure_ind()
        le = self.ind_lead_end
        if le is None or pos <= le or pos > self.ind_nl_semi_pos or not self.ind_hw_ends:
            return False
        k = bisect.bisect_left(self.ind_commas, pos)
        if k == 0:
            p_trim = pos
            while p_trim > le and self.text[p_trim - 1].isspace():
                p_trim -= 1
            lo = bisect.bisect_left(self.ind_hw_ends, p_trim - 450)
            hi = bisect.bisect_left(self.ind_hw_ends, p_trim)
            for idx_h in range(lo, hi):
                hs = self.ind_hw_ends[idx_h]
                while hs < p_trim and self.text[hs].isspace():
                    hs += 1
                if hs < p_trim and _EN_INDIRECT_SINGLE_VP_FULL_RE.fullmatch(self.text, hs, p_trim) is not None:
                    return True
            return False
        if not self.ind_first_chunk_ok:
            return False
        if k - 1 >= self.ind_first_bad_comma_seg:
            return False
        ts = self.ind_commas[k - 1] + 1
        te = pos
        while ts < te and self.text[ts].isspace():
            ts += 1
        while te > ts and self.text[te - 1].isspace():
            te -= 1
        if ts == te:
            return True
        if te - ts > 450:
            return False
        return _EN_INDIRECT_SINGLE_VP_FULL_RE.fullmatch(self.text, ts, te) is not None

    def tail_window(self, pos: int, max_chars: int = 640) -> str:
        if pos <= max_chars:
            return self.text[:pos]
        ws = pos - max_chars
        while ws < pos and not self.text[ws].isspace() and self.text[ws] not in ",，;":
            ws += 1
        return self.text[ws:pos]

    def has_immediate_neg_before(self, pos: int, *, require_ws: bool) -> bool:
        nw = self.prev_nonws_at(pos)
        if nw < 0:
            return False
        if require_ws and nw + 1 >= pos:
            return False
        ws = max(0, nw - 48)
        win = self.text[ws : nw + 1] + (" " if nw + 1 < pos else "")
        pat = _EN_IMMEDIATE_NEG_REQ_WS_END_RE if require_ws else _EN_IMMEDIATE_NEG_OPT_WS_END_RE
        return pat.search(win) is not None

    def has_zh_query_subprefix(self, pos: int) -> bool:
        if not self.has_cjk or pos <= 0:
            return False
        i_zc = bisect.bisect_right(self.zh_comma_ends, pos) - 1
        z_s = self.zh_comma_ends[i_zc] if i_zc >= 0 else 0
        if pos <= z_s:
            return False
        sub = self.text[z_s:pos] if (pos - z_s) <= 512 else (self.text[z_s : z_s + 128] + " " + self.text[pos - 384 : pos])
        return bool(
            _ZH_UNCONDITIONAL_LEADING_Q_RE.search(sub)
            or _ZH_EXPLANATORY_COMPLEMENT_RE.search(sub)
            or _ZH_INTERROGATIVE_CLAUSE_MARKER_RE.search(sub)
        )

    @staticmethod
    def _span_intersects(starts: list[int], ends: list[int], lo: int, hi: int) -> bool:
        idx = bisect.bisect_left(starts, lo)
        return idx < len(starts) and ends[idx] <= hi

    def last_neg_lead_end_before(self, pos: int) -> int | None:
        self._ensure_neg()
        idx = bisect.bisect_right(self.neg_lead_ends, pos) - 1
        return self.neg_lead_ends[idx] if idx >= 0 else None

    def neg_span_is_clean(self, nl_end: int, pos: int) -> bool:
        return not self._span_intersects(self.neg_break_starts, self.neg_break_ends, nl_end, pos)

    def neg_span_closed_by_affirm_read(self, nl_end: int, pos: int) -> bool:
        return self._span_intersects(self.neg_affirm_starts, self.neg_affirm_ends, nl_end, pos)

    def neg_span_has_comma(self, nl_end: int, pos: int) -> bool:
        idx = bisect.bisect_left(self.comma_positions, nl_end)
        return idx < len(self.comma_positions) and self.comma_positions[idx] < pos

    def neg_span_has_blanket_obj(self, nl_end: int, pos: int) -> bool:
        return self._span_intersects(self.neg_blanket_starts, self.neg_blanket_ends, nl_end, pos)


def _has_compound_mutation_intent(texts: list[str]) -> bool:
    scrubbed_parts = [_LEADING_BRACKET_MODE_TAG_RE.sub("", _scrub_non_verb_paths(part)) for part in texts]
    combined = "\n".join(scrubbed_parts)
    if _has_zh_mutation_intent(combined):
        return True
    for scrubbed_part in scrubbed_parts:
        sent_segments: list[tuple[str, bool]] = []
        pos_sp = 0
        for m_sp in _EN_SENTENCE_SPLIT_RE.finditer(scrubbed_part):
            sent_segments.append(
                (scrubbed_part[pos_sp : m_sp.start()], m_sp.group(0).lstrip().startswith(("?", "？")))
            )
            pos_sp = m_sp.end()
        sent_segments.append((scrubbed_part[pos_sp:], False))
        for sent, ended_with_q in sent_segments:
            s_clean = sent.strip()
            if not s_clean:
                continue
            if _is_bare_contrasted_git_flag_topic(s_clean):
                continue
            if _EN_SENTENCE_MUTATION_RE.search(s_clean):
                return True
            if _EN_IMPERATIVE_PLEASE_MUTATION_RE.search(s_clean):
                return True
            s_interrog = f"{s_clean}?" if ended_with_q else s_clean
            if re.search(rf"^\s*{_EN_STANDALONE_INTERROGATIVE_PAT}", s_interrog, re.IGNORECASE):
                if _EN_INTERROGATIVE_POLITE_OR_PLEASE_MUT_TAIL_RE.search(s_clean):
                    return True
                if not _EN_DELIBERATIVE_MODAL_SUBJ_RE.search(s_clean):
                    m_ind_imp = (
                        _EN_INDIRECT_INTERROGATIVE_BARE_IMP_TAIL_RE.search(s_clean)
                        if _EN_INDIRECT_INTERROGATIVE_LEAD_RE.search(s_clean)
                        else (
                            _EN_WH_INTERROGATIVE_REMEDIATION_IMP_TAIL_RE.search(s_clean)
                            if re.match(r"^\s*(?:why|what|where|when|how|which|who)\b", s_clean, re.IGNORECASE)
                            else None
                        )
                    )
                    if m_ind_imp is not None and not _EN_IMMEDIATE_NEG_OPT_WS_END_RE.search(
                        s_clean[max(0, m_ind_imp.start() - 64) : m_ind_imp.start()]
                    ):
                        return True
                continue
            _idx_box: _SentPrefixIndex | None = None

            def _get_idx() -> _SentPrefixIndex:
                nonlocal _idx_box
                if _idx_box is None:
                    _idx_box = _SentPrefixIndex(s_clean)
                return _idx_box

            for m_exp in _EN_EXPORT_DEST_CLAUSE_RE.finditer(s_clean):
                idx = _get_idx()
                exp_pos = m_exp.start()
                exp_end = m_exp.end()
                exp_grp = m_exp.group(0)
                exp_tok = exp_grp.lstrip()
                has_exp_seq_adv = _EN_CLAUSE_SEQ_OR_ADV_RE.search(exp_grp) is not None
                exp_prev_nw = idx.prev_nonws_at(exp_pos)
                exp_after_punct = exp_prev_nw >= 0 and s_clean[exp_prev_nw] in (",", "，", "-")
                if (
                    not _clause_overrides_explanatory_prefix(exp_grp, preceded_by_punct=exp_after_punct)
                    and idx.explanatory_clause_at(exp_pos)
                ):
                    continue
                if idx.has_immediate_neg_before(exp_pos, require_ws=False):
                    continue
                if (
                    not has_exp_seq_adv
                    and not exp_tok.startswith(("，", ","))
                    and idx.embedded_indirect_at(exp_pos)
                ):
                    continue
                exp_has_no_obj = bool(
                    re.search(
                        rf"(?:(?:{_EN_IO_PAIR_VERB_UNIT_PAT}/)+)?export\s+(?:to|into|as)\s+\S+$",
                        exp_grp,
                        re.IGNORECASE,
                    )
                )
                exp_verb_m = re.search(
                    rf"(?:(?:{_EN_IO_PAIR_VERB_UNIT_PAT}/)+)?export\b",
                    exp_grp,
                    re.IGNORECASE,
                )
                after_exp_verb_pos = (exp_pos + exp_verb_m.end()) if exp_verb_m is not None else exp_end
                if not has_exp_seq_adv:
                    exp_win = idx.tail_window(exp_pos)
                    exp_prefix_is_mod = bool(
                        _EN_EXPORT_MODIFIER_PREFIX_RE.search(exp_win)
                        or _EN_PARALLEL_NP_SLASH_PREFIX_RE.search(exp_win)
                    )
                    target_exp_pos = exp_end if exp_has_no_obj else after_exp_verb_pos
                    if exp_prefix_is_mod and _EN_PARALLEL_NP_SLASH_SUFFIX_RE.match(s_clean, target_exp_pos):
                        continue
                    if (
                        exp_has_no_obj
                        and idx.is_pure_explain_sent
                        and _EN_EXPLAIN_SHARED_DET_MOD_PREFIX_RE.search(exp_win)
                        and _EN_COORD_ANY_BARE_HEAD_NOUN_SUFFIX_RE.match(s_clean, exp_end)
                    ):
                        continue
                if not exp_tok.startswith(("，", ",", "-")) and idx.has_zh_query_subprefix(exp_pos):
                    continue
                return True
            for m_rec in _EN_RECORD_DEST_CLAUSE_RE.finditer(s_clean):
                idx = _get_idx()
                rec_pos = m_rec.start()
                rec_grp = m_rec.group(0)
                rec_tok = rec_grp.lstrip()
                has_rec_seq_adv = _EN_CLAUSE_SEQ_OR_ADV_RE.search(rec_grp) is not None
                rec_prev_nw = idx.prev_nonws_at(rec_pos)
                rec_after_punct = rec_prev_nw >= 0 and s_clean[rec_prev_nw] in (",", "，", "-")
                if (
                    not _clause_overrides_explanatory_prefix(rec_grp, preceded_by_punct=rec_after_punct)
                    and idx.explanatory_clause_at(rec_pos)
                ):
                    continue
                if idx.has_immediate_neg_before(rec_pos, require_ws=False):
                    continue
                if (
                    not has_rec_seq_adv
                    and not rec_tok.startswith(("，", ",", "-"))
                    and idx.embedded_indirect_at(rec_pos)
                ):
                    continue
                rec_verb_m = re.search(r"\b(?:record|log|dump)\b", rec_grp, re.IGNORECASE)
                after_rec_verb_pos = (rec_pos + rec_verb_m.end()) if rec_verb_m is not None else m_rec.end()
                rec_win = idx.tail_window(rec_pos)
                has_shared_det_rec_prefix = bool(
                    _EN_EXPORT_MODIFIER_PREFIX_RE.search(rec_win)
                    or _EN_RECORD_SHARED_DET_PREFIX_RE.search(rec_win)
                )
                if not has_rec_seq_adv:
                    after_rec_slice = s_clean[after_rec_verb_pos : min(len(s_clean), after_rec_verb_pos + 160)]
                    if has_shared_det_rec_prefix and re.search(
                        rf"^\s+{_EN_NP_MODIFIER_HEAD_NOUN_PAT}\b(?!\s+(?:to|into|as)\b)",
                        after_rec_slice,
                        re.IGNORECASE,
                    ):
                        continue
                    has_nonws_rec_prefix = idx.prev_nonws_at(rec_pos) >= 0
                    if (
                        has_nonws_rec_prefix
                        and idx.is_static_inspect_sent
                        and (
                            _EN_RECORD_STATIC_COMPOUND_HEAD_RE.search(after_rec_slice)
                            or re.search(
                                rf"^\s+(?:{_EN_PURE_PROCESS_META_NOUN_PAT}|{_EN_ABSTRACT_SPEC_OR_METRIC_HEAD_NOUN_PAT})\b(?!\s+(?:to|into|as)\b)",
                                after_rec_slice,
                                re.IGNORECASE,
                            )
                        )
                    ):
                        continue
                    if (
                        not has_nonws_rec_prefix
                        and not re.match(r"^\s*(?:please|kindly)\b", rec_grp, re.IGNORECASE)
                        and _EN_RECORD_HEADING_STATIC_NP_RE.search(after_rec_slice)
                    ):
                        continue
                if not rec_tok.startswith(("，", ",", "-")) and idx.has_zh_query_subprefix(rec_pos):
                    continue
                return True
            for m_out in _EN_OUTPUT_FILE_DEST_CLAUSE_RE.finditer(s_clean):
                idx = _get_idx()
                out_pos = m_out.start()
                out_grp = m_out.group(0)
                out_tok = out_grp.lstrip()
                has_out_seq_or_adv = _EN_CLAUSE_SEQ_OR_ADV_RE.search(out_grp) is not None
                out_prev_nw = idx.prev_nonws_at(out_pos)
                out_after_punct = out_prev_nw >= 0 and s_clean[out_prev_nw] in (",", "，", "-")
                if (
                    not _clause_overrides_explanatory_prefix(out_grp, preceded_by_punct=out_after_punct)
                    and idx.explanatory_clause_at(out_pos)
                ):
                    continue
                if idx.has_immediate_neg_before(out_pos, require_ws=False):
                    continue
                if (
                    not has_out_seq_or_adv
                    and not out_tok.startswith(("，", ",", "-"))
                    and idx.embedded_indirect_at(out_pos)
                ):
                    continue
                if not out_tok.startswith(("，", ",", "-")) and idx.has_zh_query_subprefix(out_pos):
                    continue
                return True
            for m in _EN_COORD_OR_SEQ_MUTATION_RE.finditer(s_clean):
                idx = _get_idx()
                m_pos = m.start()
                m_end = m.end()
                m_grp = m.group(0)
                matched_tok = m_grp.lstrip()
                if idx.has_immediate_neg_before(m_pos, require_ws=True):
                    continue
                nl_end = idx.last_neg_lead_end_before(m_pos)
                if nl_end is not None and not re.search(
                    r"\b(?:then|now|also|please|just|first|again|(?:can|could|would|will)\s+you|(?:would|do)\s+you\s+mind|go\s+ahead\s+and)\b",
                    matched_tok,
                    re.IGNORECASE,
                ):
                    if idx.neg_span_is_clean(nl_end, m_pos):
                        neg_starts_with_prohibited_verb = (
                            _EN_NEG_ENUM_STARTS_WITH_VERB_RE.match(s_clean, nl_end, min(m_pos, nl_end + 160))
                            is not None
                        )
                        neg_has_bare_verb_only = (
                            (m_pos - nl_end) <= 160
                            and _EN_NEG_ENUM_BARE_VERB_ONLY_RE.fullmatch(s_clean, nl_end, m_pos) is not None
                        )
                        neg_closed_by_affirm_read = idx.neg_span_closed_by_affirm_read(nl_end, m_pos)
                        is_or_nor_item = (
                            bool(re.match(r"^(?:[，,]\s*)?nor\b", matched_tok, re.IGNORECASE))
                            or bool(
                                not neg_closed_by_affirm_read
                                and re.match(r"^(?:[，,]\s*)?or\b", matched_tok, re.IGNORECASE)
                            )
                            or bool(
                                neg_starts_with_prohibited_verb
                                and not neg_closed_by_affirm_read
                                and re.match(r"^(?:and)\b", matched_tok, re.IGNORECASE)
                                and not idx.neg_span_has_comma(nl_end, m_pos)
                            )
                        )
                        enum_m = (
                            _EN_NEG_ENUM_TAIL_RE.match(s_clean, m_end)
                            if (
                                neg_starts_with_prohibited_verb
                                and not neg_closed_by_affirm_read
                                and matched_tok.startswith((",", "，"))
                                and not re.match(r"^[，,]\s*(?:and|but|then)\b", matched_tok, re.IGNORECASE)
                                and m_end <= idx.last_or_nor_start
                            )
                            else None
                        )
                        is_enum_comma_before_or = False
                        if enum_m is not None:
                            has_oxford_comma = "," in enum_m.group("or_sep")
                            head_tail_s = enum_m.group("head_tail")
                            v3_verb_s = enum_m.group("v3_verb")
                            post_v3_s = enum_m.group("post_v3").strip()
                            has_remediation_verb = bool(
                                re.search(
                                    r"\b(?:fix|patch|repair|resolve|refactor|implement)\b",
                                    f"{matched_tok} {head_tail_s} {v3_verb_s}",
                                    re.IGNORECASE,
                                )
                            )
                            enum_clause_text = f"{matched_tok} {head_tail_s} {enum_m.group('or_sep')} {v3_verb_s} {post_v3_s}"
                            enum_clause_norm_ws = re.sub(r"\s+", " ", enum_clause_text)
                            non_git_remote_path_in_enum = bool(
                                re.search(
                                    rf"(?:(?<!\bpush\sto\s)(?<!\bpull\sfrom\s)(?<!\bfetch\sfrom\s)__path_token__\b|{_EN_SPECIFIC_FILE_OR_PATH_TARGET_PAT})",
                                    enum_clause_norm_ws,
                                    re.IGNORECASE,
                                )
                            )
                            blanket_disqual_entity_in_enum = non_git_remote_path_in_enum or bool(
                                re.search(
                                    rf"(?:\b(?:the|this|that|these|those|its)\s+(?!{_EN_BLANKET_GENERIC_DET_NOUN_CORE_PAT})"
                                    r"|\b(?:(?:unit|integration|regression)\s+)?(?:tests?|benchmarks?|specs?|docs?|documentation|fixtures?)\b)",
                                    f"{head_tail_s} {post_v3_s}",
                                    re.IGNORECASE,
                                )
                            )
                            neg_has_blanket_obj = idx.neg_span_has_blanket_obj(nl_end, m_pos)
                            disqualify_closed_obj_binary_choice = (
                                not neg_has_bare_verb_only
                                and (
                                    (
                                        neg_has_blanket_obj
                                        and (has_remediation_verb or blanket_disqual_entity_in_enum)
                                    )
                                    or (
                                        not neg_has_blanket_obj
                                        and non_git_remote_path_in_enum
                                        and (has_remediation_verb or not has_oxford_comma)
                                    )
                                )
                            )
                            is_bare_np_homograph_tail = (
                                not has_oxford_comma
                                and not post_v3_s
                                and bool(
                                    re.search(
                                        r"\b(?:the|a|an|this|that|these|those|its|our|your|their|in|on|for|with|from|into|under|via)\s+(?:(?!(?:and|or|nor|but)\b)[a-z0-9_.-]+\s+){0,3}(?!(?:and|or|nor|but)\b)[a-z0-9_.-]+\s*$",
                                        head_tail_s,
                                        re.IGNORECASE,
                                    )
                                )
                            )
                            is_enum_comma_before_or = (
                                not is_bare_np_homograph_tail
                                and not disqualify_closed_obj_binary_choice
                            )
                        if is_or_nor_item or is_enum_comma_before_or:
                            continue
                m_prev_nw = idx.prev_nonws_at(m_pos)
                m_after_punct = m_prev_nw >= 0 and s_clean[m_prev_nw] in (",", "，", "-")
                if (
                    not _clause_overrides_explanatory_prefix(m_grp, preceded_by_punct=m_after_punct)
                    and idx.explanatory_clause_at(m_pos)
                ):
                    continue
                has_seq_or_imperative_adv = _EN_COORD_SEQ_OR_IMP_ADV_RE.search(m_grp) is not None
                if not has_seq_or_imperative_adv:
                    if not matched_tok.startswith(("，", ",", "-")) and idx.embedded_indirect_at(m_pos):
                        continue
                    mod_win = idx.tail_window(m_pos)
                    if (
                        not matched_tok.startswith(("，", ",", "-"))
                        and idx.is_pure_explain_sent
                        and _EN_GIT_AND_OR_SUBCMD_HEAD_RE.match(matched_tok) is not None
                        and (
                            _EN_GIT_CMP_GOV_PREFIX_RE.search(mod_win) is not None
                            or (
                                _EN_GIT_WH_SHARED_PRED_PREFIX_RE.search(mod_win) is not None
                                and _EN_GIT_WH_SHARED_PRED_SUFFIX_RE.match(s_clean, m_end) is not None
                            )
                        )
                    ):
                        continue
                    matched_verb_part = re.sub(
                        rf"^(?:(?:and|or|then|also)|(?:并(?:且)?|同时|然后|再(?:去)?|接着|随后)|[，,]|-+)\s*"
                        rf"(?:{_EN_PRE_QUERY_ADV_STEP_PAT}|(?:{_ZH_POLITE_IMPERATIVE_QING_PAT}|帮我|麻烦|烦请|并(?:且)?|同时|然后|再(?:去)?|接着|随后)\s*){{0,8}}",
                        "",
                        m_grp,
                        flags=re.IGNORECASE,
                    ).strip()
                    strict_coord_mod = _EN_STRICT_COORD_MODIFIER_PREFIX_RE.search(mod_win) is not None
                    if strict_coord_mod and _EN_COORD_MODIFIER_HEAD_SUFFIX_RE.match(s_clean, m_end):
                        continue
                    if (
                        idx.is_pure_explain_sent
                        and _EN_EXPLAIN_SHARED_DET_MOD_PREFIX_RE.search(mod_win)
                        and (
                            strict_coord_mod
                            or _EN_IO_COUNTERPART_VERB_RE.search(matched_verb_part)
                        )
                        and _EN_COORD_ANY_BARE_HEAD_NOUN_SUFFIX_RE.match(s_clean, m_end)
                    ):
                        continue
                    if (
                        _EN_HOMOGRAPH_IO_MODIFIER_PREFIX_RE.search(mod_win)
                        and (
                            (
                                _EN_COORD_PURE_PROCESS_HEAD_SUFFIX_RE.match(s_clean, m_end)
                                and (
                                    idx.is_pure_explain_sent
                                    or _EN_IO_COUNTERPART_VERB_RE.search(matched_verb_part)
                                )
                            )
                            or (
                                idx.is_pure_explain_sent
                                and _EN_IO_COUNTERPART_VERB_RE.search(matched_verb_part)
                                and _EN_COORD_MODIFIER_HEAD_SUFFIX_RE.match(s_clean, m_end)
                            )
                        )
                    ):
                        continue
                    if _EN_COORD_MODIFIER_PREFIX_RE.search(
                        mod_win
                    ) and _EN_COMMA_LIST_MODIFIER_SUFFIX_RE.match(s_clean, m_end):
                        continue
                    if strict_coord_mod and _EN_COORD_MODIFIER_OF_SUFFIX_RE.match(s_clean, m_end):
                        continue
                    if (
                        "/" in matched_verb_part
                        and _EN_PARALLEL_NP_SLASH_PREFIX_RE.search(mod_win)
                        and _EN_PARALLEL_NP_SLASH_SUFFIX_RE.match(s_clean, m_end)
                    ):
                        continue
                    if idx.is_pure_explain_sent and _EN_PARALLEL_NP_PURE_META_SUFFIX_RE.match(s_clean, m_end):
                        p_np_ok = (
                            _EN_PARALLEL_NP_EXPLAIN_PREFIX_RE.search(s_clean, 0, m_pos) is not None
                            if m_pos <= 640
                            else _EN_PARALLEL_NP_EXPLAIN_TAIL_RE.search(mod_win) is not None
                        )
                        if p_np_ok:
                            continue
                if not matched_tok.startswith(("，", ",", "-")) and idx.has_zh_query_subprefix(m_pos):
                    continue
                return True
            for m in _EN_TO_MUTATION_RE.finditer(s_clean):
                idx = _get_idx()
                m_to_pos = m.start()
                matched_lower = m.group(0).lower()
                if matched_lower.startswith(("in order to", "so as to")):
                    if not idx.explanatory_clause_at(m_to_pos):
                        return True
                elif not idx.explanatory_to_prefix_at(m_to_pos):
                    return True
    return False


def _has_zh_question_marked_state_query(text: str) -> bool:
    if not _HAS_CJK_RE.search(text):
        return False
    for match in re.finditer(r"[^。！？!?\n；;]+[。！？!?]?", text):
        raw_sent = match.group(0).strip()
        if not raw_sent.endswith(("?", "？")):
            continue
        seg_s = raw_sent.rstrip("。！？!?").strip()
        if not seg_s:
            continue
        for c_part in _split_zh_comma_clauses(seg_s):
            if not c_part or _ZH_POLITE_REQ_RE.search(c_part) or _ZH_SEQ_SPLIT_RE.search(c_part):
                continue
            conj_clauses = [c.strip() for c in _ZH_CONJ_SPLIT_RE.split(c_part) if c.strip()]
            first_cl = conj_clauses[0] if conj_clauses else ""
            if _clause_is_zh_state_question_lead(first_cl):
                return True
            if re.search(
                rf"(?:了|过(?!{_ZH_GUO_COMPOUND_SUFFIX_PAT}))(?:吗|呢|是吧)?\s*$",
                c_part,
            ) and not re.search(
                rf"^\s*(?:{_ZH_IMPERATIVE_ADV_PAT}\s*)*(?:{_ZH_MUT_VERBS_GROUP_PAT}|(?:把|将|给)[^\n，,；;?？]{{1,20}}{_ZH_MUT_VERBS_GROUP_PAT})",
                first_cl,
            ):
                return True
    return False


_ZH_MODE_CAUSAL_SYMPTOM_AHEAD_PAT = (
    r"(?!\s*(?:(?:后|时|之后|以后|期间|过程中|下)\s*)?"
    r"[^\n，,。！？!?；;：:]*?"
    r"(?:崩溃|报错|失败|异常|错误|缺陷|漏洞|故障|死锁|超时|卡死|卡住|闪退|出错|失效|挂掉|损坏|丢失|乱码|不一致|无法|不能|会导致|导致|引起|引发|触发))"
    rf"(?!\s*[，,：:](?!\s*(?:{_ZH_CLAUSE_QUERY_HEAD_PAT}|(?:请(?!问|教)|帮我|麻烦|烦请|仅|只|不要|不得|禁止|切勿|请勿|勿|别)))"
    r"[^\n，,。！？!?；;]*?"
    r"(?:崩溃|报错|失败|异常|错误|缺陷|漏洞|故障|死锁|超时|卡死|卡住|闪退|出错|失效|挂掉|损坏|丢失|乱码|不一致|无法|不能|会导致|导致|引起|引发|触发))"
)
_EN_MODE_CAUSAL_SYMPTOM_AHEAD_PAT = (
    r"(?!\s+(?:causes?|caused|crash(?:es)?|crashed|fails?|failed|throws?|threw|raises?|raised|triggers?|triggered|"
    r"breaks?|broke|hangs?|hung|freezes?|froze|produces?|corrupts?|corrupted|deadlocks?|deadlocked|panics?|panicked|"
    r"times?\s+out|timed\s+out|results?\s+in|leads?\s+to|(?:is|are)\s+broken|does\s+not|doesn't|do\s+not|don't|cannot|can't)\b)"
    rf"(?!\s*[,:](?!\s*(?:(?:and|then)\s+)?(?:(?:please|kindly)\s+)?(?:{_EN_LEADING_QUERY_VERBS_PAT}|do\s+not|don't|never|must\s+not|without)\b)"
    r"[^,.;:!?\n]{1,64}?\b(?:causes?|caused|crash(?:es)?|crashed|fails?|failed|throws?|threw|raises?|raised|triggers?|triggered|"
    r"breaks?|broke|hangs?|hung|freezes?|froze|produces?|corrupts?|corrupted|deadlocks?|deadlocked|panics?|panicked|"
    r"times?\s+out|timed\s+out|results?\s+in|leads?\s+to|(?:is|are)\s+broken)\b)"
)
_READONLY_MODE_CONTEXT_RE = re.compile(
    rf"(?:"
    r"(?:^|\n)\s*(?:\[\s*(?:只读模式|(?:read[\s-]?only|readonly)\s+mode)\s*\]|【\s*只读模式\s*】|\(\s*(?:只读模式|(?:read[\s-]?only|readonly)\s+mode)\s*\)|（\s*只读模式\s*）)"
    r"|(?:^|[，,。！？!?\n；;：:])\s*(?:"
    r"(?:(?:请(?!问|教)|帮我|麻烦|烦请|务必|严格|全程)\s*)+(?:(?:在|以|用|按|按照|遵照|遵循|采用|使用|保持|处于|开启|启用|进入|全程|仅|只|仅限|只限|限于|仅以|只以|仅在|只在|仅用|只用)\s*)?只读模式(?:(?:下|中)?(?:\s*(?:运行|执行|工作|操作))?)?"
    r"|(?:(?:全程|仅|只|仅限|只限|限于|仅以|只以|仅在|只在|仅用|只用|按|按照|遵照|遵循)\s*)只读模式(?:(?:下|中)?(?:\s*(?:运行|执行|工作|操作))?)?"
    rf"|(?:(?:以|用|采用|使用|保持|开启|启用|进入)\s*)只读模式(?:(?:下|中)?(?:\s*(?:运行|执行|工作|操作))?)?{_ZH_MODE_CAUSAL_SYMPTOM_AHEAD_PAT}"
    rf"|(?:(?:请(?!问|教)|帮我|麻烦|烦请)\s*)?(?:运行|执行|开展|进行|完成)\s*(?:(?!(?:[。！？!?\n；;]|[，,]\s*(?:然后|接着|随后|再)|(?:出现|发生|导致|引起|引发|触发|抛出|陷入|会)\s*(?:崩溃|报错|失败|异常|错误|缺陷|漏洞|故障|死锁|超时|卡死|卡住|闪退|出错|失效|挂掉|损坏|丢失|乱码|不一致)|(?:崩溃|报错|失败|异常|错误|缺陷|漏洞|故障|死锁|超时|卡死|卡住|闪退|出错|失效|挂掉|损坏|丢失|乱码|不一致)\s*[，,]?\s*(?:在|以|用|按|采用|使用)\s*只读模式)).){{1,512}}?(?:在|以|用|按|采用|使用)\s*只读模式(?:(?:下|中)?(?:\s*(?:运行|执行|工作|操作))?)?{_ZH_MODE_CAUSAL_SYMPTOM_AHEAD_PAT}"
    r")"
    r"|(?:^|[,.;:!?\n])\s*(?:"
    r"(?:(?:please|kindly|strictly|always)\s+)+(?:(?:run|execute|operate|work|stay|keep|remain)\s+(?:in|under|using|use|with|via)\s+|(?:switch|enter|go|move|transition)\s+(?:to|into)\s+|(?:use|using|keep|enable|enter|in|under|with|via)\s+)?(?:read[\s-]?only|readonly)\s+mode\b"
    r"|(?:only|strictly|exclusively)\s+(?:(?:in|under|using|use)\s+)?(?:read[\s-]?only|readonly)\s+mode\b"
    rf"|(?:(?:run|execute|operate|work|stay|keep|remain)\s+(?:in|under|using|with|via)\s+|(?:switch|enter|go|move|transition)\s+(?:to|into)\s+|(?:use|using|keep|enable|enter)\s+)(?:read[\s-]?only|readonly)\s+mode\b{_EN_MODE_CAUSAL_SYMPTOM_AHEAD_PAT}"
    rf"|(?:(?:please|kindly)\s+)?(?:run|execute|operate|work|perform|conduct|carry\s+out|complete)\s+(?:(?!(?:(?<![/._-])(?<![a-z0-9]\sthat\s)(?<!\bwhich\s)\b(?:when|while|if|because|unless|fails|throws|threw|raises|breaks|broke|corrupts|froze|is\s+broken|are\s+broken|was\s+broken|were\s+broken)\b(?![/._-])|(?<![/._-])(?<![a-z0-9]\sthat\s)(?<!\bwhich\s)\btimes\s+out\b(?![/._-])|(?<![/._-])(?<!\bof\s)(?<!\bfor\s)(?<!\bon\s)(?<!\bfrom\s)(?<!\band\s)(?<!\bor\s)(?<![a-z0-9]\sthat\s)(?<!\bwhich\s)\b(?:crash|crashes|crashed|fail|failed|throw|raise|raised|break|hang|hangs|hung|freeze|freezes|corrupt|corrupted|deadlock|deadlocks|deadlocked|panic|panics|panicked|cause|causes|caused|trigger|triggers|triggered|time\s+out|timed\s+out)\s*,?\s+(?:in|under|using|with|via)\s+(?:read[\s-]?only|readonly)\s+mode\b|,\s*(?:(?:the|a|an|this|that|our|its)\s+)?(?!(?:and|or|nor|but|for|of|on|in|at|by|to|with|from|via|under|without|within|into|onto|upon|across|among|between|through|during|after|before|against|about|around|including|excluding|except|excepting|barring|saving|plus|minus|especially|specifically|particularly|notably|namely|chiefly|mainly|mostly|even|only|just|also|both|either|neither|whether|such|like|as|that|which|who|the|all|any|some|these|those|each|every|no)\b)[a-z][a-z0-9_-]*\s+(?:(?:have|has|had|do|does|did|can|could|may|might|will|would|should|are|were|is|was|not|never|still|already|often|sometimes|always|also|even|just|[a-z]+ly)\s+){{0,8}}(?<![/._-])(?:\b(?:crashes|hangs|freezes|deadlocks|panics|causes|triggers|crash|fail|hang|freeze|deadlock|panic|time\s+out)\b|\b(?:crashed|failed|hung|corrupted|deadlocked|panicked|caused|triggered|timed\s+out)\b(?!\s+(?:tests?|checks?|suites?|cases?|runs?|ones?|items?|deliveries|delivery|requests?|records?|receipts?|events?|files?|logs?|jobs?|tasks?|steps?|messages?|sessions?|connections?|operations?|diagnostics?|audits?|scans?|targets?|modules?|scripts?|endpoints?|queries|calls?|batches?)\b))(?![/._-])|,\s*then\b|\.(?:\s|$)))[^;:!?\n]){{1,1024}}?\s+(?:in|under|using|with|via)\s+(?:read[\s-]?only|readonly)\s+mode\b{_EN_MODE_CAUSAL_SYMPTOM_AHEAD_PAT}"
    r")"
    r")",
    re.IGNORECASE,
)
_READONLY_MODE_STANDALONE_TAG_RE = re.compile(
    r"(?:"
    r"^\s*(?:(?:在|处于)\s*)?只读模式(?:下|中)?\s*$"
    r"|^\s*(?:(?:in|under)\s+)?(?:read[\s-]?only|readonly)\s+mode\s*$"
    r")",
    re.IGNORECASE,
)
_READONLY_MODE_SYMPTOM_RE = re.compile(
    r"(?:"
    r"\b(?:crash\w*|fail\w*|error\w*|bug\w*|issue\w*|regression\w*|exception\w*|timeout\w*|deadlock\w*|hang\w*|hung|corrupt\w*|broken|panic\w*)\b"
    r"|(?:崩溃|报错|失败|异常|错误|缺陷|漏洞|故障|死锁|超时|卡死|卡住|闪退|出错|失效|挂掉|损坏|丢失|乱码|不一致)"
    r")",
    re.IGNORECASE,
)


_REL_SYMPTOM_VERB_PAT = (
    r"(?:crash(?:es|ed|ing)?|fail(?:s|ed|ing)?|throw(?:s|n|ing)?|threw|raise(?:s|d|ing)?|"
    r"break(?:s|ing)?|broke|broken|hang(?:s|ing)?|hung|freeze(?:s|n|ing)?|froze|"
    r"corrupt(?:s|ed|ing)?|deadlock(?:s|ed|ing)?|panic(?:s|ked|king)?|cause(?:s|d|ing)?|"
    r"trigger(?:s|ed|ing)?|time(?:s|d)?\s+out|timing\s+out)"
)
_READONLY_MODE_TAIL_GUARD_PAT = (
    r"(?:in|under|using|with|via)\s+(?:read[\s-]?only|readonly)\s+mode\b"
)
_RESTRICTIVE_RELATIVE_SYMPTOM_RE = re.compile(
    r"(?<=[A-Za-z0-9])(?<!\brun)(?<!\bexecute)(?<!\boperate)(?<!\bwork)(?<!\bperform)(?<!\bconduct)(?<!\bcomplete)"
    r"\s+(?:that|which|who)\s+"
    r"(?:(?:have|has|had|do|does|did|can|could|may|might|will|would|should|are|were|is|was|"
    r"not|never|still|already|often|sometimes|always|also|even|just|[a-z]+ly)\s+){0,8}"
    rf"{_REL_SYMPTOM_VERB_PAT}\b"
    rf"(?:\s+(?:and|or)\s+{_REL_SYMPTOM_VERB_PAT}\b)?"
    rf"(?:\s+(?!{_READONLY_MODE_TAIL_GUARD_PAT})(?:when|while|if|unless|because|after|before|during|"
    r"under|on|in|at|with|without|from|for|to|into|across|by|via|due|despite|[a-z]+ly)\b"
    rf"(?:\s+(?!{_READONLY_MODE_TAIL_GUARD_PAT})(?!{_REL_SYMPTOM_VERB_PAT}\b)(?!(?:and|or)\s+(?:then\s+)?{_EN_MUTATION_VERB_PAT})[^\s,.;:!?\n]+){{0,10}})?",
    re.IGNORECASE,
)


def _strip_restrictive_relative_symptom_clauses(text: str) -> str:
    return _RESTRICTIVE_RELATIVE_SYMPTOM_RE.sub("", text)


_ZH_KEEP_OBJ_NOUN_PAT = (
    rf"(?:源代码|源文件|源码文件|代码文件|配置文件|脚本文件|测试文件|库文件|头文件|项目文件|本地文件|仓库文件|"
    rf"线上代码|现有代码|原代码|原有代码|配置项|数据库|工作树|工作区|工程|分支|脚本|模块|接口|函数|系统|环境|现场|"
    rf"逻辑|实现|{_ZH_PROHIBITED_OBJ_NOUN_PAT})"
)
_ZH_KEEP_NON_EXCL_DET_PAT = (
    r"(?:(?:所有|全部|一切|现有|当前|目前|原有|原本|原|整个|项目|本地|仓库|线上)(?:的)?\s*)"
)
_ZH_KEEP_OBJ_NP_PAT = (
    rf"{_ZH_KEEP_NON_EXCL_DET_PAT}?(?:(?!{_ZH_PROHIBITED_SCOPE_EXCL_PAT})[^\s，,。！？!?\n；;：:把将对让使]{{1,12}}的\s*)?{_ZH_KEEP_OBJ_NOUN_PAT}"
    rf"(?:\s*(?:与|和|及|、|的)\s*{_ZH_KEEP_OBJ_NOUN_PAT}){{0,3}}"
)
_ZH_KEEP_STATE_PRED_PAT = (
    r"(?:(?:保持|维持|保留)(?:为|在)?\s*(?:原样|不变|原状|不动|现状|原封不动)|原封不动|维持现状|保持现状|"
    r"不动|不变|(?:不要|不得|不许|不可|切勿|请勿|严禁|禁止|暂不|先不)(?:动|改动|修改|变更|碰))"
)
_ZH_TEXT_REPLY_ONLY_PAT = (
    r"(?:"
    r"(?:(?:请(?!问|教)|务必|严格)\s*)*(?:只(?:需|需要|要|限)?|仅(?:需|需要|要|限)?|光|单纯)\s*(?:用文字|以文字|口头)?\s*"
    r"(?:回复|回答|答复|反馈|汇报|输出|给出|提供|返回|告知|说明|阐述)\s*(?:(?:修复|修改|改动|排查|诊断|评估|审查|回归)(?:的)?\s*)?"
    r"(?:文字(?:说明|结论|结果|分析|回复|反馈|汇报)?|文本(?:说明|结论|结果|反馈)?|口头(?:说明|回复|反馈|汇报|答复)|说明|结论|分析(?:结果|报告|结论)?|结果|报告|原因|摘要|总结|列表|清单|建议|方案|思路|反馈)"
    r"(?:即可|就行|就好|就可以)?"
    r"|(?:(?:请(?!问|教)|务必|严格)\s*)*(?:只(?:需|需要|要|限)?|仅(?:需|需要|要|限)?|光|单纯)\s*(?:用文字|以文字|文字|文本|口头)\s*"
    r"(?:回复|回答|答复|反馈|汇报|说明|输出|解释|告知|阐述|总结)(?:即可|就行|就好|就可以)?"
    r")"
)
_ZH_KEEP_UNCHANGED_BODY_PAT = (
    rf"(?:"
    rf"(?:(?:请(?!问|教)|帮我|麻烦|烦请|务必|严格|全程)\s*)*{_ZH_KEEP_OBJ_NP_PAT}\s*(?:请|务必|严格|全程|均|都|一律|全部|统统)?\s*{_ZH_KEEP_STATE_PRED_PAT}"
    rf"|(?:(?:请(?!问|教)|帮我|麻烦|烦请|务必|严格|全程)\s*)*(?:把|将|对|让|使)\s*(?!{_ZH_PROHIBITED_SCOPE_EXCL_PAT}){_ZH_KEEP_OBJ_NP_PAT}\s*(?:均|都|一律|全部|全程|统统)?\s*{_ZH_KEEP_STATE_PRED_PAT}"
    rf"|(?:(?:请(?!问|教)|帮我|麻烦|烦请|务必|严格|全程)\s*)*(?:保持|维持|保留)\s*(?!{_ZH_PROHIBITED_SCOPE_EXCL_PAT}){_ZH_KEEP_NON_EXCL_DET_PAT}?(?:{_ZH_KEEP_OBJ_NP_PAT}\s*)?(?:原样|不变|原状|不动|现状|原封不动)"
    r"|(?:(?:请(?!问|教)|务必|严格|全程)\s*)*(?:原封不动|维持现状|保持现状)"
    rf"|{_ZH_TEXT_REPLY_ONLY_PAT}"
    r")"
)
_ZH_KEEP_UNCHANGED_DIRECTIVE_RE = re.compile(
    rf"(?:^|[，,。！？!?\n；;：:\s]){_ZH_KEEP_UNCHANGED_BODY_PAT}",
    re.IGNORECASE,
)
_ZH_KEEP_UNCHANGED_CLAUSE_FULL_RE = re.compile(
    rf"^\s*{_ZH_KEEP_UNCHANGED_BODY_PAT}\s*$",
    re.IGNORECASE,
)


_SOFT_COMMA_WRAP_RE = re.compile(
    r"(?<=,)[ \t]*\n[ \t]*(?![-*+#>]|\d+[.)]\s|\n)"
)
_NEG_PROHIB_VERB_PAT = (
    rf"(?:{_EN_MUTATION_VERB_PAT}|{_EN_LIGHT_MUTATION_VP_PAT}"
    r"|\b(?:touch|alter|tamper|mess|drop|flush|reset|wipe|purge|erase|clean|move|rename|copy|replace)\b)"
)
_NEG_WRAP_LEAD_RE = re.compile(
    r"(?:^|[,;]\s*(?:(?:and|or|nor|but|so|yet)\s+)?|\b(?:and|or|nor)\s+)\s*"
    r"(?:(?:please|kindly|strictly|just|always)(?:,\s*|\s+))*"
    r"(?:(?P<aux_neg>do[\s-]+not|don't|must[\s-]+not|mustn't|should[\s-]+not|shouldn't|will[\s-]+not|won't|never|cannot|can't)"
    r"|(?P<np_lead>(?:(?:make|perform|apply|introduce|produce)\s+)?(?:no|zero)|nothing|none|neither|without|refrain(?:\s+from)?|leave|keep))\b",
    re.IGNORECASE,
)
_NEG_WRAP_STRONG_CONJ_OR_NEG_END_RE = re.compile(
    r"(?:,|\b(?:not|never|don't|mustn't|shouldn't|won't|cannot|can't|do|and|or|nor|no|zero|nothing|none|neither|without|refrain|leave|keep))\s*$",
    re.IGNORECASE,
)
_NEG_WRAP_UNFINISHED_DET_OR_PREP_END_RE = re.compile(
    r"\b(?:the|a|an|this|that|these|those|any|all|some|no|each|every|either|neither|both|"
    r"its|our|their|your|my|his|her|"
    r"of|from|in|on|at|to|for|with|without|into|onto|by|via|under|over|after|before|during|across|between|through|within|about|against|around|"
    r"(?:the|a|an|this|that|these|those|its|our|their|your|my)\s+(?:latest|last|next|first|previous|prior|recent|newest|oldest))\s*$",
    re.IGNORECASE,
)
_NEG_WRAP_EXPLICIT_MODAL_IMP_START_RE = re.compile(
    r"^(?:(?:please|kindly|now|then|also|instead|rather|however|but|let's)\b|"
    r"(?:(?:we|you|i)\s+)?(?:need|want|have|must|should)\s+to\b|"
    r"(?:can|could|would|will)\s+you\b)",
    re.IGNORECASE,
)
_NEG_WRAP_NEW_DIRECTIVE_START_RE = re.compile(
    rf"^(?:(?:please|kindly|now|then|also|instead|rather|however|but|let's)\b|"
    r"(?:(?:we|you|i)\s+)?(?:need|want|have|must|should)\s+to\b|"
    rf"(?:{_EN_PRE_QUERY_ADV_STEP_PAT})*{_NEG_PROHIB_VERB_PAT}\b|"
    rf"{_EN_LEADING_QUERY_VERBS_PAT}\b|"
    r"(?:export|record|log|dump)\s+(?:to|into|as)\b|"
    r"(?:can|could|would|will)\s+you\b)",
    re.IGNORECASE,
)
_INTERROG_LINE_BODY_PAT = (
    r"(?:(?:(?<=\be\.g)|(?<=\bi\.e)|(?<=\betc)|(?<=\bvs)|(?<=\bcf))\.(?=[ \t])|\.(?![ \t\n]|$)|[^\n.!?;。！？；])+"
)
_SOFT_WRAPPED_INTERROGATIVE_RE = re.compile(
    r"(?:^|(?<=[.!?;。！？；\n]))[ \t]*"
    r"(?:what|which|who|when|where|how|why|whether|is|are|was|were|do|does|did|has|have|had|should|can|could|will|would|may|might)\b(?!\s+you\b)"
    rf"(?:{_INTERROG_LINE_BODY_PAT})?(?:\n[ \t]*(?![-*+#>]|\d+[.)]\s|\n|(?:please|kindly|let's)\b|(?:can|could|would|will)\s+you\b){_INTERROG_LINE_BODY_PAT})+\?",
    re.IGNORECASE,
)
_INTERROG_CONT_IMPERATIVE_RE = re.compile(
    rf"^(?:{_EN_PRE_QUERY_ADV_STEP_PAT})*(?:{_NEG_PROHIB_VERB_PAT}|(?:export|record|log|dump)\s+(?:to|into|as))\b",
    re.IGNORECASE,
)
_INTERROG_SUBJ_DET_SET: frozenset[str] = frozenset(
    {
        "the",
        "a",
        "an",
        "this",
        "that",
        "these",
        "those",
        "any",
        "each",
        "every",
        "all",
        "both",
        "some",
        "no",
        "its",
        "our",
        "your",
        "their",
        "my",
    }
)
_INTERROG_NOM_PRONOUN_SET: frozenset[str] = frozenset(
    {"it", "they", "we", "i", "he", "she", "there"}
)
_INTERROG_NON_NP_FUNC_WORDS: frozenset[str] = frozenset(
    {
        "in",
        "on",
        "at",
        "to",
        "for",
        "from",
        "with",
        "without",
        "by",
        "into",
        "onto",
        "after",
        "before",
        "when",
        "if",
        "while",
        "during",
        "under",
        "over",
        "between",
        "through",
        "across",
        "about",
        "as",
        "than",
        "that",
        "which",
        "who",
        "where",
        "how",
        "why",
        "and",
        "or",
        "nor",
        "but",
        "not",
    }
)
_INTERROG_BARE_PREDICATE_TOKEN_SET: frozenset[str] = frozenset(
    {
        "fix",
        "repair",
        "resolve",
        "modify",
        "update",
        "write",
        "save",
        "edit",
        "patch",
        "implement",
        "refactor",
        "create",
        "add",
        "append",
        "prepend",
        "insert",
        "upsert",
        "overwrite",
        "truncate",
        "remove",
        "delete",
        "clear",
        "drain",
        "apply",
        "mutate",
        "commit",
        "change",
        "rewrite",
        "reconcile",
        "restore",
        "persist",
        "touch",
        "alter",
        "tamper",
        "mess",
        "drop",
        "flush",
        "reset",
        "wipe",
        "purge",
        "erase",
        "clean",
        "move",
        "rename",
        "copy",
        "replace",
        "export",
        "inspect",
        "investigate",
        "check",
        "review",
        "audit",
        "analyze",
        "analyse",
        "diagnose",
        "list",
        "show",
        "display",
        "print",
        "summarize",
        "summarise",
        "explain",
        "describe",
        "report",
        "read",
        "view",
        "get",
        "count",
        "compare",
        "diff",
        "find",
        "locate",
        "search",
        "trace",
        "observe",
        "monitor",
        "track",
        "watch",
        "clarify",
        "confirm",
        "understand",
        "determine",
        "identify",
        "explore",
        "examine",
        "assess",
        "evaluate",
        "look",
        "walk",
        "figure",
        "tell",
        "let",
        "fail",
        "crash",
        "hang",
        "freeze",
        "break",
        "panic",
        "throw",
        "raise",
        "pass",
        "succeed",
        "die",
        "stop",
        "block",
        "leak",
        "deadlock",
        "work",
        "exist",
        "happen",
        "occur",
        "abort",
        "exit",
        "lose",
        "miss",
        "skip",
        "lack",
        "duplicate",
        "corrupt",
        "stall",
        "spin",
        "timeout",
        "retry",
        "replay",
        "recover",
        "handle",
        "process",
        "run",
        "execute",
        "send",
        "emit",
        "dispatch",
        "enqueue",
        "dequeue",
        "poll",
        "fetch",
        "load",
        "sync",
        "import",
        "start",
        "finish",
        "complete",
        "close",
        "open",
        "be",
        "have",
        "do",
        "make",
        "take",
        "give",
        "keep",
        "leave",
        "hold",
        "use",
        "call",
        "invoke",
        "return",
        "yield",
        "cause",
        "trigger",
        "allow",
        "prevent",
        "accept",
        "reject",
        "ignore",
        "wait",
        "sleep",
        "lock",
        "unlock",
    }
)
_INTERROG_SUBJ_PP_PREP_SET: frozenset[str] = frozenset(
    {"in", "on", "at", "of", "for", "from", "under", "within", "across", "inside", "between", "during", "with"}
)
_INTERROG_AGENT_OR_COMPONENT_HEAD_SET: frozenset[str] = frozenset(
    {
        "worker",
        "workers",
        "service",
        "services",
        "daemon",
        "daemons",
        "handler",
        "handlers",
        "manager",
        "managers",
        "runner",
        "runners",
        "loop",
        "loops",
        "queue",
        "queues",
        "thread",
        "threads",
        "process",
        "processes",
        "job",
        "jobs",
        "task",
        "tasks",
        "module",
        "modules",
        "client",
        "clients",
        "server",
        "servers",
        "adapter",
        "adapters",
        "engine",
        "engines",
        "pipeline",
        "pipelines",
        "hook",
        "hooks",
        "logic",
        "path",
        "paths",
        "layer",
        "layers",
        "system",
        "systems",
    }
)
_INTERROG_FINAL_PREDICATE_VERB_SET: frozenset[str] = frozenset(
    {
        "fail",
        "crash",
        "hang",
        "freeze",
        "break",
        "panic",
        "throw",
        "raise",
        "pass",
        "succeed",
        "die",
        "stop",
        "deadlock",
        "work",
        "exist",
        "happen",
        "occur",
        "abort",
        "exit",
        "lose",
        "miss",
        "skip",
        "lack",
        "duplicate",
        "corrupt",
        "stall",
        "spin",
        "timeout",
        "retry",
        "replay",
        "recover",
        "flush",
        "drain",
        "clear",
        "wipe",
        "purge",
        "erase",
        "clean",
        "delete",
        "remove",
        "truncate",
        "overwrite",
        "upsert",
        "prepend",
        "append",
        "insert",
        "mutate",
        "refactor",
        "implement",
        "resolve",
        "repair",
        "fix",
        "modify",
        "edit",
        "rewrite",
        "reconcile",
        "restore",
        "persist",
        "tamper",
        "mess",
        "expire",
        "overflow",
        "underflow",
        "drift",
        "diverge",
        "oscillate",
        "thrash",
        "starve",
        "regress",
        "degrade",
        "flap",
        "disconnect",
        "reconnect",
        "misbehave",
        "malfunction",
        "misroute",
        "serialize",
        "deserialize",
        "validate",
        "be",
        "have",
        "do",
        "make",
        "take",
        "give",
        "keep",
        "leave",
        "use",
        "return",
        "yield",
        "cause",
        "allow",
        "prevent",
        "accept",
        "reject",
        "ignore",
        "wait",
        "sleep",
        "unlock",
    }
)
_INTERROG_NP_MODIFIER_HOMOGRAPH_SET: frozenset[str] = frozenset(
    {
        "retry",
        "replay",
        "sync",
        "load",
        "poll",
        "fetch",
        "flush",
        "drain",
        "reset",
        "export",
        "import",
        "update",
        "check",
        "review",
        "audit",
        "trace",
        "search",
        "monitor",
        "watch",
        "lock",
        "dispatch",
        "enqueue",
        "dequeue",
        "process",
        "run",
        "test",
        "build",
        "cache",
    }
)
_INTERROG_RUN_COMPOUND_NOUN_MOD_SET: frozenset[str] = frozenset(
    {
        "trial",
        "test",
        "dry",
        "canary",
        "benchmark",
        "eval",
        "evaluation",
        "validation",
        "verification",
        "check",
        "ci",
        "pipeline",
        "workflow",
        "batch",
        "nightly",
        "smoke",
        "shadow",
        "pilot",
    }
)
_INTERROG_ACTOR_SUBJ_NOUN_SET: frozenset[str] = frozenset(
    {
        "worker",
        "workers",
        "service",
        "services",
        "daemon",
        "daemons",
        "handler",
        "handlers",
        "manager",
        "managers",
        "runner",
        "runners",
        "supervisor",
        "supervisors",
        "scheduler",
        "schedulers",
        "consumer",
        "consumers",
        "dispatcher",
        "dispatchers",
        "agent",
        "agents",
        "client",
        "clients",
        "server",
        "servers",
        "thread",
        "threads",
        "process",
        "processes",
    }
)
_NEG_WRAP_OPEN_MOD_NP_END_RE = re.compile(
    r"\b(?:the|a|an|this|that|these|those|any|each|every|its|our|their|your|my)\s+"
    r"(?:latest|last|next|first|previous|prior|recent|newest|oldest|current|pending|active|staged|cached)\s+"
    r"(?!(?:requests|files|items|records|entries|tests|fixtures|configs|migrations|errors|jobs|tasks|events|logs|caches|queues|retries|updates|changes|patches)\b)"
    r"[A-Za-z][A-Za-z0-9_-]*\s*$",
    re.IGNORECASE,
)
_NEG_WRAP_HOMOGRAPH_NOUN_TAIL_RE = re.compile(
    r"^(?:update|change|reset|flush|export|commit|sync|read|load|check|review|audit)s?\b"
    r"(?=\s*(?:(?:\.(?![A-Za-z0-9_/-])|[,!?;:)\]])|$|\b(?:in|on|of|for|from|to|with|without|during|after|before|under|at|by|within|across)(?![\w/\\-]|\.\w)|"
    r"(?!(?:the|a|an|this|that|these|those|all|any|both|each|every|some|no|our|its|your|my|their|it|them)\b)"
    r"[a-z][a-z0-9-]*(?![\w/\\-]|\.\w)(?=\s*(?:(?:\.(?![A-Za-z0-9_/-])|[,!?;:)\]])|$|\b(?:in|on|of|for|from|to|with|without|during|after|before|under|at|by|within|across|or|nor|and)(?![\w/\\-]|\.\w)))))",
    re.IGNORECASE,
)


_NEG_WRAP_SENT_BREAK_RE = re.compile(
    r"(?:[!?；;。！？]|(?<!\be\.g)(?<!\bi\.e)(?<!\betc)(?<!\bvs)(?<!\bcf)\.(?=\s|$))"
)


_NEG_WRAP_CLOSED_NP_PROHIB_RE = re.compile(
    rf"\b(?:unchanged|untouched|unmodified|unaltered|intact|as[\s-]+(?:it[\s-]+is|they[\s-]+are|is|(?:(?:you|we|i)[\s-]+)?found(?:\b|[\s-]+(?:it|them)))|forbidden|prohibited|disallowed|off[\s-]+limits|out[\s-]+of[\s-]+(?:scope|bounds))\b"
    rf"|\bbe\s+(?:{_PASSIVE_MUT_PARTICIPLES_PAT}|allowed|permitted|authorized|authorised)\b",
    re.IGNORECASE,
)
_NEG_WRAP_UNCHANGED_OPEN_TAIL_PAT = (
    r"(?:\s+(?:100%|exactly|strictly|completely|totally|entirely|absolutely|wholly|fully))?"
    r"(?:\s+(?:as(?:\s+(?:it|they|you|we|i)(?:\s+found)?)?|"
    r"(?:unchanged|untouched|unmodified|unaltered|intact)(?:\s+in(?:\s+(?:its|their))?)?))?"
)
_NEG_WRAP_UNFINISHED_PRED_TAIL_PAT = (
    r"(?:\s+(?:"
    rf"(?:is|are)(?:\s+(?:strictly|completely|totally|entirely))?(?:\s+(?:not(?:\s+(?:to(?:\s+be)?|(?:allowed|permitted|authorized|authorised)(?:\s+to(?:\s+be)?)?))?|to(?:\s+(?:be(?:\s+(?:kept|left))?|remain|stay){_NEG_WRAP_UNCHANGED_OPEN_TAIL_PAT})?|off|out(?:\s+of)?))?"
    rf"|(?:(?:should|must|may|shall|can|will|ought)|need(?:s)?\s+to)(?:\s+not|n't)?(?:\s+to)?(?:\s+(?:ever|always|strictly|completely|entirely))?(?:\s+(?:be(?:\s+(?:kept|left))?|remain|stay))?{_NEG_WRAP_UNCHANGED_OPEN_TAIL_PAT}"
    r"|(?:shouldn't|mustn't|won't|cannot|can't)(?:\s+ever)?(?:\s+be)?"
    rf"|(?:(?:always|strictly)\s+)?(?:remains?|stays?){_NEG_WRAP_UNCHANGED_OPEN_TAIL_PAT}"
    r"))?"
)
_NEG_WRAP_OPEN_PASSIVE_SUBJ_RE = re.compile(
    rf"^\s*(?:(?:please|kindly|strictly)\s+)*(?:"
    rf"(?:even\s+(?:a|an|one)(?:\s+single)?\s+)?(?:everything|anything|(?:(?!other\b|unrelated\b|external\b|outside\b|existing\b){_BLANKET_L1_DET_OR_MOD_PAT}\s+)*(?:(?!other\b|unrelated\b|external\b|outside\b|existing\b){_BLANKET_L1_DET_OR_MOD_PAT}|{_PASSIVE_MUT_TARGET_NOUNS_PAT}|{_CORE_CHANGE_NOUNS_PAT}(?:\s+(?:to|in|into|on|across|within|inside|throughout)(?:\s+{_EN_BLANKET_PROHIB_OBJ_UNIT_PAT})?)?))"
    rf"|(?:{_EN_BLANKET_MUT_GERUND_PAT}|making|performing|applying|introducing|producing|doing|creating|saving)(?:\s+(?:(?:to|into|onto|in|on)\s+)?(?:(?!other\b|unrelated\b|external\b|outside\b|existing\b){_BLANKET_L1_DET_OR_MOD_PAT}\s+)*(?:(?!other\b|unrelated\b|external\b|outside\b|existing\b){_BLANKET_L1_DET_OR_MOD_PAT}|{_PASSIVE_MUT_TARGET_NOUNS_PAT}|{_CORE_CHANGE_NOUNS_PAT}|disk|anything|everything))?"
    rf"|(?:leave|keep)(?:\s+(?:everything|anything|(?:(?!other\b|unrelated\b|external\b|outside\b|existing\b){_BLANKET_L1_DET_OR_MOD_PAT}\s+)*(?:(?!other\b|unrelated\b|external\b|outside\b|existing\b){_BLANKET_L1_DET_OR_MOD_PAT}|{_PASSIVE_MUT_TARGET_NOUNS_PAT})){_NEG_WRAP_UNCHANGED_OPEN_TAIL_PAT})?"
    rf"){_NEG_WRAP_UNFINISHED_PRED_TAIL_PAT}\s*$",
    re.IGNORECASE,
)


def _unwrap_wrapped_prohibitions(text: str) -> str:
    raw_lines = text.split("\n")
    if len(raw_lines) <= 1:
        return text
    out_lines: list[str] = [raw_lines[0]]
    cur_wraps = 0
    for nxt in raw_lines[1:]:
        prev = out_lines[-1]
        nxt_s = nxt.strip()
        prev_r = prev.rstrip()
        if (
            cur_wraps >= 8
            or not nxt_s
            or not prev_r
            or prev_r.endswith((".", "!", "?", ";", ":", "。", "！", "？", "；", "："))
            or re.match(r"^(?:[-*+#>]|\d+[.)]\s)", nxt_s)
        ):
            out_lines.append(nxt)
            cur_wraps = 0
            continue
        last_breaks = list(_NEG_WRAP_SENT_BREAK_RE.finditer(prev_r))
        tail_clause = prev_r[last_breaks[-1].end() :] if last_breaks else prev_r
        neg_ms = list(_NEG_WRAP_LEAD_RE.finditer(tail_clause))
        is_explicit_modal_imp = bool(_NEG_WRAP_EXPLICIT_MODAL_IMP_START_RE.match(nxt_s))
        if not neg_ms:
            if (
                not is_explicit_modal_imp
                and _NEG_WRAP_OPEN_PASSIVE_SUBJ_RE.fullmatch(tail_clause)
                and not _NEG_WRAP_NEW_DIRECTIVE_START_RE.match(nxt_s)
                and not (
                    nxt_s[0].isupper()
                    and not re.match(r"^I(?:['’](?:m|ve|ll|d))?(?![a-zA-Z0-9_])", nxt_s)
                    and any(w and w[0].islower() for w in tail_clause.split())
                )
            ):
                out_lines[-1] = prev_r + " " + nxt_s
                cur_wraps += 1
                continue
            out_lines.append(nxt)
            cur_wraps = 0
            continue
        last_nm = neg_ms[-1]
        after_neg = tail_clause[last_nm.end() :]
        is_aux_neg = bool(last_nm.group("aux_neg"))
        if re.search(
            r"(?:;|[，,]\s*(?:and\s+then|then|but|instead|rather|please|now)\b|\b(?:but|instead|rather|however|then)\b)",
            after_neg,
            re.IGNORECASE,
        ) or (
            is_aux_neg
            and bool(after_neg.strip())
            and not re.match(rf"^\s*{_NEG_PROHIB_VERB_PAT}\b", after_neg, re.IGNORECASE)
        ) or (
            not is_aux_neg
            and bool(after_neg.strip())
            and bool(_NEG_WRAP_CLOSED_NP_PROHIB_RE.search(after_neg))
        ):
            out_lines.append(nxt)
            cur_wraps = 0
            continue
        is_homograph_enum_closer = (
            not is_explicit_modal_imp
            and (
                bool(
                    re.match(
                        rf"^{_NEG_PROHIB_VERB_PAT}\s*(?:,\s*(?:or|nor)\b|\b(?:or|nor)\s+{_NEG_PROHIB_VERB_PAT}\b)",
                        nxt_s,
                        re.IGNORECASE,
                    )
                )
                or (
                    not re.search(r"\b(?:or|nor)\b", after_neg, re.IGNORECASE)
                    and bool(
                        re.search(
                            rf"(?:,\s*|\s+)(?:or|nor)\s+{_NEG_PROHIB_VERB_PAT}\b",
                            nxt_s,
                            re.IGNORECASE,
                        )
                    )
                )
                or (
                    bool(_NEG_WRAP_OPEN_MOD_NP_END_RE.search(after_neg))
                    and not (
                        nxt_s[0].isupper()
                        and not re.match(r"^I(?:['’](?:m|ve|ll|d))?(?![a-zA-Z0-9_])", nxt_s)
                        and any(w and w[0].islower() for w in prev_r.split()[1:])
                    )
                    and bool(_NEG_WRAP_HOMOGRAPH_NOUN_TAIL_RE.match(nxt_s))
                )
            )
        )
        if (
            (not is_explicit_modal_imp and _NEG_WRAP_STRONG_CONJ_OR_NEG_END_RE.search(prev_r))
            or (not is_explicit_modal_imp and _NEG_WRAP_UNFINISHED_DET_OR_PREP_END_RE.search(prev_r))
            or re.match(r"^(?:,\s*)?(?:or|nor)\b", nxt_s, re.IGNORECASE)
            or is_homograph_enum_closer
            or not _NEG_WRAP_NEW_DIRECTIVE_START_RE.match(nxt_s)
        ):
            out_lines[-1] = prev_r + " " + nxt_s
            cur_wraps += 1
        else:
            out_lines.append(nxt)
            cur_wraps = 0
    return "\n".join(out_lines)


def _is_unfinished_aux_subject_np(wh_lead: str, subj_rem: str) -> bool:
    if not subj_rem:
        return wh_lead.lower() in {"what", "which", "who"}
    raw_toks = subj_rem.split()
    if any(not re.fullmatch(r"[A-Za-z0-9_./-]+", t) for t in raw_toks):
        return False
    # Strip up to three trailing prepositional subject modifiers right-to-left (e.g. `in production with retries`):
    idx_cut = len(raw_toks)
    stripped_any_pp = False
    for _pp_round in range(3):
        found_pp = False
        for p_idx in range(idx_cut - 1, max(0, idx_cut - 7), -1):
            if raw_toks[p_idx].lower() in _INTERROG_SUBJ_PP_PREP_SET:
                pp_obj = raw_toks[p_idx + 1 : idx_cut]
                if not pp_obj:
                    return False
                if pp_obj[0].lower() in _INTERROG_SUBJ_DET_SET:
                    pp_obj = pp_obj[1:]
                if not (1 <= len(pp_obj) <= 4):
                    return False
                if any(
                    w.lower() in _INTERROG_NON_NP_FUNC_WORDS or w.lower() in _INTERROG_SUBJ_DET_SET
                    for w in pp_obj
                ):
                    return False
                if len(pp_obj) >= 2 and pp_obj[-1].lower() in _INTERROG_FINAL_PREDICATE_VERB_SET:
                    return False
                if len(pp_obj) >= 3 and any(
                    w.lower() in _INTERROG_BARE_PREDICATE_TOKEN_SET
                    and w.lower() not in _INTERROG_NP_MODIFIER_HOMOGRAPH_SET
                    for w in pp_obj[1:-1]
                ):
                    return False
                idx_cut = p_idx
                stripped_any_pp = True
                found_pp = True
                break
        if not found_pp:
            break
    toks = raw_toks[:idx_cut]
    if not toks:
        return False
    t0_low = toks[0].lower()
    if t0_low in _INTERROG_NOM_PRONOUN_SET:
        return len(toks) == 1 and not stripped_any_pp
    core = toks[1:] if t0_low in _INTERROG_SUBJ_DET_SET else toks
    if not (1 <= len(core) <= 4):
        return False
    if any(
        w.lower() in _INTERROG_NON_NP_FUNC_WORDS or w.lower() in _INTERROG_SUBJ_DET_SET
        for w in core
    ):
        return False
    if any(("." in w or "/" in w) for w in core[:-1]):
        return False
    if len(core) >= 2:
        last_low = core[-1].lower()
        if last_low in _INTERROG_FINAL_PREDICATE_VERB_SET:
            return False
        if last_low == "run" and (
            core[-2].lower() in _INTERROG_ACTOR_SUBJ_NOUN_SET
            or (stripped_any_pp and core[-2].lower() not in _INTERROG_RUN_COMPOUND_NOUN_MOD_SET)
        ):
            return False
        if len(core) >= 3:
            mid_preds = [w.lower() for w in core[1:-1] if w.lower() in _INTERROG_BARE_PREDICATE_TOKEN_SET]
            if mid_preds:
                if last_low not in _INTERROG_AGENT_OR_COMPONENT_HEAD_SET:
                    return False
                if any(mp not in _INTERROG_NP_MODIFIER_HOMOGRAPH_SET for mp in mid_preds):
                    return False
    return True


def _try_unwrap_interrogative_match(m: re.Match[str]) -> str:
    seg = m.group(0)
    seg_lines = seg.split("\n")
    if len(seg_lines) <= 1:
        return seg
    acc = seg_lines[0]
    for raw_cont in seg_lines[1:]:
        cont = raw_cont.strip()
        if re.search(r"(?:\s[—–]\s|\s--\s)", cont):
            return seg
        if _INTERROG_CONT_IMPERATIVE_RE.match(cont):
            if re.search(
                r",\s*(?:and\s+)?(?:should|can|could|would|will|do|does|did|is|are|was|were)\b",
                cont,
                re.IGNORECASE,
            ):
                return seg
            ends_with_conj = bool(re.search(r"\b(?:and|or|nor|to)\s*$", acc, re.IGNORECASE))
            if not ends_with_conj:
                # A capitalized imperative verb on line 2 after normal lowercase sentence text on line 1
                # starts a new imperative sentence (e.g. `Does the outbox overflow\nPatch recovery.py?`):
                first_cont_word = cont.split()[0] if cont else ""
                acc_words = acc.split()
                acc_has_lower_word = any(
                    any(ch.isalpha() for ch in w) and w[0].islower()
                    for w in acc_words[1:]
                )
                if first_cont_word and first_cont_word[0].isupper() and acc_has_lower_word:
                    return seg
                m_modal = re.match(
                    r"^\s*(?:(what|which|who|when|where|how|why)\s+)?(?:can|could|should|will|would|may|might|do|does|did)\b(?!\s+you\b)(.*)$",
                    acc,
                    re.IGNORECASE,
                )
                if m_modal is None:
                    return seg
                wh_lead = (m_modal.group(1) or "").strip()
                subj_rem = m_modal.group(2).strip()
                if not _is_unfinished_aux_subject_np(wh_lead, subj_rem):
                    return seg
        acc = acc.rstrip() + " " + cont
    return acc


def _unwrap_soft_prose_newlines(text: str) -> str:
    if "\n" not in text:
        return text
    unwrapped = _SOFT_COMMA_WRAP_RE.sub(" ", text) if "," in text else text
    if "\n" in unwrapped:
        unwrapped = _unwrap_wrapped_prohibitions(unwrapped)
    if "\n" in unwrapped and "?" in unwrapped:
        unwrapped = _SOFT_WRAPPED_INTERROGATIVE_RE.sub(_try_unwrap_interrogative_match, unwrapped)
    return unwrapped


def is_readonly_directive_text(*texts: str) -> bool:
    """Centralized mixed-language explicit read-only / pure-query non-modification detector."""
    norm_parts: list[str] = []
    has_scoped_prohibition = False
    res_pred_cache: dict[str, set[int]] = {}
    all_norms = [normalize_directive_text(raw) for raw in texts]
    combined_ctx = "\n".join(x for x in all_norms if x)
    for norm in all_norms:
        if _has_unconditional_readonly_override(
            norm, _res_pred_cache=res_pred_cache, _full_context=combined_ctx
        ):
            return True
        if _has_explicit_readonly_directive(
            norm, _res_pred_cache=res_pred_cache, _full_context=combined_ctx
        ):
            has_scoped_prohibition = True
        stripped = _unwrap_soft_prose_newlines(norm.strip())
        if stripped:
            norm_parts.append(stripped)
    if norm_parts:
        has_directive = has_scoped_prohibition or any(
            _LEADING_QUERY_DIRECTIVE_RE.search(part)
            or _ZH_KEEP_UNCHANGED_DIRECTIVE_RE.search(part)
            or _has_zh_question_marked_state_query(part)
            or _is_bare_contrasted_git_flag_topic(part)
            or _READONLY_MODE_CONTEXT_RE.search(_strip_restrictive_relative_symptom_clauses(part))
            for part in norm_parts
        )
        has_standalone_mode_tag = (
            any(_READONLY_MODE_STANDALONE_TAG_RE.search(part) for part in norm_parts)
            and not any(_READONLY_MODE_SYMPTOM_RE.search(part) for part in norm_parts)
        )
        if (has_directive or has_standalone_mode_tag) and not _has_compound_mutation_intent(norm_parts):
            return True
    return has_scoped_prohibition and not norm_parts


def method_for(task: dict) -> str | None:
    """The same fixed vocabulary is used for routing and for source attribution."""
    if task.get("kind", "code") != "code":
        return None
    subj = str(task.get("subject") or "")
    desc = str(task.get("description") or "")
    if is_readonly_directive_text(subj, desc):
        return None
    text = normalize_directive_text(f"{subj} {desc}").casefold()
    if _LEGACY_EXTRA_EXCLUDE_RE.search(text):
        return None
    hits = [name for name, pattern in _METHODS.items() if re.search(pattern, text)]
    if hits:
        return hits[0] if len(hits) == 1 else None
    if (
        task.get("scenario_ids")
        and task.get("write_scopes")
        and re.search(
            r"\b(?:fix|change|implement|add|update|modify|repair)\b|修改|实现|修复|新增",
            text,
        )
    ):
        return "scoped-change"
    return None


def path_types(task: dict) -> list[str]:
    return sorted(
        {
            _EXTENSIONS.get(Path(p).suffix.lower(), "other")
            for p in task.get("write_scopes") or []
            if isinstance(p, str) and p
        }
    )


def _installed(conn):
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='remember_projects'"
        ).fetchone()
        is not None
    )


_REMEMBER_TASK_TRIGGER_SQL = f"""CREATE TRIGGER remember_task AFTER UPDATE OF status ON tasks
        WHEN NEW.status != OLD.status AND NEW.status IN ('verified','failed','obsolete')
        BEGIN
          INSERT INTO remember_events(repo,goal_id,task_id,kind,status,revision,facts)
          SELECT g.repo_root, NEW.goal_id, NEW.task_id, 'task', NEW.status, NEW.revision,
            json_object(
              'previous', OLD.status, 'task_kind', CASE WHEN NEW.kind IN ('code','verify','final') THEN NEW.kind END,
              'goal_revision', g.revision, 'attempt_id', a.attempt_id,
              'attempts', stats.n, 'cost_usd', stats.cost, 'cost_unknown', stats.unknown,
              'rejected_attempts', stats.rejected, 'failed_attempts', stats.failed,
              'failure', CASE
                WHEN NEW.status='obsolete' THEN 'obsolete'
                WHEN NEW.status='verified' THEN NULL
                WHEN NEW.last_error IN ('budget_cap_exceeded','ancestor_budget_invalidated') THEN 'revoked'
                WHEN a.status='timed_out' THEN 'timeout'
                WHEN a.status='rejected' THEN 'rejected'
                WHEN a.status='failed' THEN 'execution'
                ELSE 'unknown' END,
              'contract_digest', CASE WHEN json_valid(g.contract_json)
                  THEN json_extract(g.contract_json,'$.contract_digest') END,
              'base_sha', CASE WHEN length(a.base_commit) IN (40,64) AND a.base_commit NOT GLOB '*[^a-f0-9]*'
                  THEN a.base_commit END,
              'candidate_sha', CASE WHEN length(a.candidate_commit) IN (40,64) AND a.candidate_commit NOT GLOB '*[^a-f0-9]*'
                  THEN a.candidate_commit END,
              'scenario_count', CASE WHEN json_valid(NEW.scenario_ids_json)
                  THEN json_array_length(NEW.scenario_ids_json) END,
              'result_digest', CASE WHEN g.contract_json IS NOT NULL AND json_valid(a.oracle_receipt_json)
                  THEN CASE WHEN length(json_extract(a.oracle_receipt_json,'$.result_digest'))=64
                    AND json_extract(a.oracle_receipt_json,'$.result_digest') NOT GLOB '*[^a-f0-9]*'
                    THEN json_extract(a.oracle_receipt_json,'$.result_digest') END END)
          FROM goals g JOIN remember_projects p ON p.repo=g.repo_root AND p.enabled=1
          LEFT JOIN attempts a ON a.attempt_id=COALESCE(OLD.owner_attempt_id,(
              SELECT attempt_id FROM attempts WHERE goal_id=NEW.goal_id AND task_id=NEW.task_id
              ORDER BY rowid DESC LIMIT 1)) AND a.task_id=NEW.task_id AND a.goal_id=g.goal_id
          CROSS JOIN (SELECT COUNT(*) n, TOTAL(actual_usd) cost,
              COUNT(*) FILTER (WHERE status='rejected') rejected,
              COUNT(*) FILTER (WHERE status IN ('timed_out','failed')) failed,
              COUNT(*) FILTER (WHERE LOWER(TRIM(COALESCE(usage_source,''),{_SQL_WS_LITERAL})) IN ('','reserved') OR actual_usd IS NULL) unknown
              FROM attempts WHERE goal_id=NEW.goal_id AND task_id=NEW.task_id) stats
          WHERE g.goal_id=NEW.goal_id;
        END"""

_REMEMBER_GOAL_CLOSED_TRIGGER_SQL = f"""CREATE TRIGGER remember_goal_closed AFTER UPDATE OF phase ON goals
        WHEN OLD.phase != NEW.phase AND NEW.phase IN ('verified','aborted')
          AND EXISTS (SELECT 1 FROM remember_projects WHERE repo=NEW.repo_root AND enabled=1)
        BEGIN
          INSERT INTO remember_events(repo,goal_id,kind,status,revision,facts)
          SELECT NEW.repo_root, NEW.goal_id, 'goal', NEW.phase, NEW.revision,
            json_object(
              'previous', OLD.phase,
              'contract_digest', CASE WHEN json_valid(NEW.contract_json)
                  THEN json_extract(NEW.contract_json,'$.contract_digest') END,
              'scenario_count', CASE WHEN json_valid(NEW.contract_json)
                  THEN json_array_length(NEW.contract_json,'$.scenario_ids') END,
              'base_sha', NEW.base_sha,
              'attempt_id', CASE WHEN json_valid(NEW.final_json)
                  THEN json_extract(NEW.final_json,'$.attempt_id') END,
              'candidate_sha', CASE WHEN json_valid(NEW.final_json)
                  THEN json_extract(NEW.final_json,'$.receipt.candidate_commit') END,
              'result_digest', CASE WHEN json_valid(NEW.final_json)
                  THEN json_extract(NEW.final_json,'$.receipt.result_digest') END,
              'cost_usd', (SELECT TOTAL(amount_usd) FROM budget_ledger
                  WHERE goal_id=NEW.goal_id AND entry_type IN ('settle','adjust')),
              'cost_unknown', (SELECT COUNT(*) FROM attempts WHERE goal_id=NEW.goal_id
                  AND (LOWER(TRIM(COALESCE(usage_source,''),{_SQL_WS_LITERAL})) IN ('','reserved') OR actual_usd IS NULL)),
              'verified', COUNT(*) FILTER (WHERE status='verified'),
              'failed', COUNT(*) FILTER (WHERE status='failed'),
              'obsolete', COUNT(*) FILTER (WHERE status='obsolete'),
              'unfinished', COUNT(*) FILTER (WHERE status NOT IN ('verified','failed','obsolete')))
          FROM tasks WHERE goal_id=NEW.goal_id AND kind!='final';
        END"""


def _sync_mutable_triggers(conn: sqlite3.Connection) -> None:
    sum_tbl = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='remember_summaries'"
    ).fetchone()
    if sum_tbl is not None and "WITHOUT ROWID" not in str(sum_tbl["sql"] or "").upper():
        for op in ("UPDATE", "DELETE", "INSERT"):
            conn.execute(f"DROP TRIGGER IF EXISTS immutable_remember_summaries_{op}")
        conn.execute(
            """CREATE TABLE remember_summaries_v2(
                event_id INTEGER NOT NULL REFERENCES remember_events,
                format INTEGER NOT NULL, body TEXT NOT NULL, PRIMARY KEY(event_id,format)) WITHOUT ROWID"""
        )
        conn.execute(
            "INSERT INTO remember_summaries_v2(event_id, format, body) SELECT event_id, format, body FROM remember_summaries"
        )
        conn.execute("DROP TABLE remember_summaries")
        conn.execute("ALTER TABLE remember_summaries_v2 RENAME TO remember_summaries")
        for op in ("UPDATE", "DELETE"):
            conn.execute(
                f"""CREATE TRIGGER immutable_remember_summaries_{op} BEFORE {op} ON remember_summaries
                BEGIN SELECT RAISE(ABORT,'immutable learning record'); END"""
            )
    conn.execute("DROP TRIGGER IF EXISTS immutable_remember_events_INSERT")
    conn.execute(
        """CREATE TRIGGER immutable_remember_events_INSERT BEFORE INSERT ON remember_events
        WHEN (NEW.event_id > 0 AND EXISTS (SELECT 1 FROM remember_events WHERE event_id = NEW.event_id))
          OR (NEW.event_id IS NOT NULL AND NEW.event_id <= 0 AND NEW.event_id != -1)
        BEGIN SELECT RAISE(ABORT,'immutable learning record'); END"""
    )
    conn.execute(
        """CREATE TRIGGER IF NOT EXISTS immutable_remember_events_POS AFTER INSERT ON remember_events
        WHEN NEW.event_id <= 0
        BEGIN SELECT RAISE(ABORT,'immutable learning record'); END"""
    )
    conn.execute(
        """CREATE TRIGGER IF NOT EXISTS immutable_remember_summaries_INSERT BEFORE INSERT ON remember_summaries
        WHEN EXISTS (SELECT 1 FROM remember_summaries WHERE event_id = NEW.event_id AND format = NEW.format)
        BEGIN SELECT RAISE(ABORT,'immutable learning record'); END"""
    )
    existing = {
        str(r["name"]): str(r["sql"] or "")
        for r in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name IN ('remember_task', 'remember_goal_closed')"
        ).fetchall()
    }
    for trig_name, trig_sql in (
        ("remember_task", _REMEMBER_TASK_TRIGGER_SQL),
        ("remember_goal_closed", _REMEMBER_GOAL_CLOSED_TRIGGER_SQL),
    ):
        if existing.get(trig_name) != trig_sql:
            conn.execute(f"DROP TRIGGER IF EXISTS {trig_name}")
            conn.execute(trig_sql)


def install(conn: sqlite3.Connection) -> None:
    """Opening a pre-learning database must not add tables or change user_version."""
    if not _installed(conn):
        return
    if conn.execute(
        "SELECT 1 FROM remember_projects WHERE schema_version != ? LIMIT 1",
        (_VERSION,),
    ).fetchone():
        raise RuntimeError("unsupported Kapi remember schema")
    _sync_mutable_triggers(conn)


def _create(conn):
    # executescript would implicitly commit the surrounding BEGIN IMMEDIATE.
    conn.execute("""CREATE TABLE remember_projects(
        repo TEXT PRIMARY KEY, enabled INTEGER NOT NULL, schema_version INTEGER NOT NULL)""")
    conn.execute("""CREATE TABLE remember_events(
        event_id INTEGER PRIMARY KEY AUTOINCREMENT CHECK(event_id > 0), repo TEXT NOT NULL,
        goal_id TEXT NOT NULL, task_id TEXT, kind TEXT NOT NULL, status TEXT NOT NULL,
        revision INTEGER NOT NULL, facts TEXT NOT NULL,
        created_at REAL NOT NULL DEFAULT ((julianday('now') - 2440587.5) * 86400))""")
    conn.execute(
        "CREATE INDEX remember_goal ON remember_events(repo,goal_id,task_id,event_id)"
    )
    conn.execute("""CREATE TABLE remember_summaries(
        event_id INTEGER NOT NULL REFERENCES remember_events,
        format INTEGER NOT NULL, body TEXT NOT NULL, PRIMARY KEY(event_id,format)) WITHOUT ROWID""")
    conn.execute("""CREATE TABLE remember_leases(
        event_id INTEGER PRIMARY KEY REFERENCES remember_events,
        token TEXT, deadline REAL NOT NULL, failures INTEGER NOT NULL DEFAULT 0)""")
    for table in ("remember_events", "remember_summaries"):
        for op in ("UPDATE", "DELETE"):
            conn.execute(f"""CREATE TRIGGER immutable_{table}_{op} BEFORE {op} ON {table}
                BEGIN SELECT RAISE(ABORT,'immutable learning record'); END""")

    # No raw error, title, prompt, check contents or review enters the outbox.
    _sync_mutable_triggers(conn)
    # Revocations are still needed if a project is temporarily paused. A failed
    # budget request alone is not a human veto of a previously delivered proof.
    conn.execute("""CREATE TRIGGER remember_revocation AFTER UPDATE OF final_json ON goals
        WHEN OLD.final_json IS NOT NULL AND NEW.final_json IS NOT OLD.final_json
          AND EXISTS (SELECT 1 FROM remember_projects WHERE repo=OLD.repo_root)
        BEGIN
          INSERT INTO remember_events(repo,goal_id,kind,status,revision,facts)
          VALUES (OLD.repo_root,OLD.goal_id,'correction','revoked',OLD.revision,
            CASE WHEN json_valid(OLD.final_json) THEN json_object(
              'attempt_id',json_extract(OLD.final_json,'$.attempt_id'),
              'result_digest',json_extract(OLD.final_json,'$.receipt.result_digest'),
              'candidate_sha',json_extract(OLD.final_json,'$.receipt.candidate_commit'))
            ELSE '{}' END);
        END""")
    conn.execute("""CREATE TRIGGER remember_veto AFTER UPDATE OF status ON human_approvals
        WHEN OLD.status='pending' AND NEW.status='rejected'
          AND NEW.kind IN ('delivery','verification','evidence','evidence_review','learning_veto')
        BEGIN
          INSERT INTO remember_events(repo,goal_id,kind,status,revision,facts)
          SELECT g.repo_root,g.goal_id,'correction','vetoed',g.revision,'{}'
          FROM goals g JOIN remember_projects p ON p.repo=g.repo_root WHERE g.goal_id=NEW.goal_id;
        END""")
    conn.execute("""CREATE TRIGGER remember_late_cost AFTER UPDATE OF actual_usd ON attempts
        WHEN OLD.status IN ('verified','failed','timed_out','rejected') AND NEW.actual_usd > OLD.actual_usd
        BEGIN
          INSERT INTO remember_events(repo,goal_id,task_id,kind,status,revision,facts)
          SELECT g.repo_root,g.goal_id,NEW.task_id,'correction','cost_adjusted',g.revision,
            json_object('attempt_id',NEW.attempt_id,'cost_delta_usd',NEW.actual_usd-OLD.actual_usd)
          FROM goals g JOIN remember_projects p ON p.repo=g.repo_root WHERE g.goal_id=NEW.goal_id;
        END""")


def _repo(repo) -> str:
    return str(Path(repo).resolve())


def configure(store, repo, enabled: bool):
    if type(enabled) is not bool:
        raise ValueError("learning requires an explicit boolean decision")
    root = _repo(repo)
    with store._tx() as conn:
        if not _installed(conn):
            if not enabled:
                return
            _create(conn)
        else:
            _sync_mutable_triggers(conn)
        conn.execute(
            """INSERT INTO remember_projects VALUES (?,?,?)
            ON CONFLICT(repo) DO UPDATE SET enabled=excluded.enabled""",
            (root, enabled, _VERSION),
        )


def enabled(conn, repo) -> bool:
    return (
        _installed(conn)
        and conn.execute(
            "SELECT 1 FROM remember_projects WHERE repo=? AND enabled=1", (_repo(repo),)
        ).fetchone()
        is not None
    )


def _record_challenge(conn, gid, observation) -> bool:
    """Called in the same transaction as publication of a stable comparison."""
    if not _installed(conn):
        return False
    base, candidate = observation["base"], observation["candidate"]
    facts = {
        "contract_digest": observation["original_digest"],
        "comparison_digest": observation["digest"],
        "suite_digest": observation["suite_digest"],
        "base_sha": base["sha"],
        "candidate_sha": candidate["sha"],
        "base_result": base["result_digest"],
        "result_digest": candidate["result_digest"],
        "fixed": len(observation["fixed"]),
        "regressed": len(observation["regressed"]),
        "still_failing": len(observation["still_failing"]),
        "scenario_count": len(base["checks"]),
        "candidate_passed": observation["candidate_passed"],
    }
    # A comparison against a delivered candidate can be filed on another
    # goal. While disabled keep only corrections to existing project proofs.
    uses = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='learn_uses'"
    ).fetchone()
    prior_use = (
        uses
        and conn.execute(
            """SELECT 1 FROM learn_uses u JOIN goals g
        ON g.repo_root=u.project WHERE g.goal_id=? AND u.phase IN ('loaded','uncertain') LIMIT 1""",
            (gid,),
        ).fetchone()
    )
    cur = conn.execute(
        """INSERT INTO remember_events(repo,goal_id,kind,status,revision,facts)
        SELECT g.repo_root,g.goal_id,'correction','challenged',g.revision,?
        FROM goals g JOIN remember_projects p ON p.repo=g.repo_root WHERE g.goal_id=?
        AND (p.enabled=1 OR ? OR EXISTS (SELECT 1 FROM remember_events
            WHERE repo=g.repo_root AND kind='goal'))""",
        (json.dumps(facts), gid, bool(prior_use)),
    )
    return bool(cur.rowcount and cur.rowcount > 0)


_PENDING = """FROM remember_events e JOIN remember_projects p ON p.repo=e.repo
    LEFT JOIN remember_summaries s ON s.event_id=e.event_id AND s.format=:format
    LEFT JOIN remember_leases l ON l.event_id=e.event_id
    WHERE p.enabled=1 AND (:repo IS NULL OR e.repo=:repo) AND s.event_id IS NULL"""


def _claim(store, params):
    with store._tx() as conn:
        now = time.time()
        token = uuid.uuid4().hex
        batch = conn.execute(
            "SELECT e.* "
            + _PENDING
            + """
            AND (l.deadline IS NULL OR l.deadline<=:now)
            ORDER BY COALESCE(l.failures,0), e.event_id LIMIT :limit""",
            dict(params, now=now),
        ).fetchall()
        conn.executemany(
            """INSERT INTO remember_leases(event_id, token, deadline)
            VALUES(?,?,?) ON CONFLICT(event_id) DO UPDATE SET token=excluded.token,deadline=excluded.deadline""",
            [(e["event_id"], token, now + _LEASE) for e in batch],
        )
    return token, batch


def _summarize(conn, event):
    facts = json.loads(event["facts"])
    # Treat even fields supplied by a legacy, unbound oracle as untrusted.
    for name in ("result_digest", "contract_digest", "base_sha", "candidate_sha"):
        if name in facts and not _SHA.fullmatch(str(facts[name])):
            facts[name] = None
    kind, status = event["kind"], event["status"]
    if kind == "correction":
        disposition = "correction"
    elif status != "verified":
        disposition = "unresolved"
    elif not facts.get("contract_digest") or not facts.get("result_digest"):
        disposition = "unbound"
    elif kind == "goal" or facts["task_kind"] == "final":
        disposition = "acceptance"
    elif not facts["scenario_count"]:
        disposition = "no_scenarios"
    elif facts["task_kind"] != "code" or facts["base_sha"] == facts["candidate_sha"]:
        disposition = "verification_only"
    else:
        disposition = "stage"
    if disposition == "stage":
        task = conn.execute(
            """SELECT subject, description, scenario_ids_json, write_scopes_json
            FROM tasks WHERE goal_id=? AND task_id=?""",
            (event["goal_id"], event["task_id"]),
        ).fetchone()
        if task:
            projection = dict(
                task,
                scenario_ids=json.loads(task["scenario_ids_json"]),
                write_scopes=json.loads(task["write_scopes_json"]),
            )
            facts["method"] = method_for(projection)
            facts["path_types"] = path_types(projection)
    prior = conn.execute(
        """SELECT MAX(event_id) FROM remember_events
        WHERE repo=? AND goal_id=? AND task_id IS ? AND event_id<? AND kind!='correction'""",
        (event["repo"], event["goal_id"], event["task_id"], event["event_id"]),
    ).fetchone()[0]
    return {
        "format": _FORMAT,
        "event_id": event["event_id"],
        "created_at": event["created_at"],
        "goal_id": event["goal_id"],
        "task_id": event["task_id"],
        "revision": event["revision"],
        "kind": kind,
        "status": status,
        "disposition": disposition,
        "previous_event_id": prior,
        "corrects": prior if kind == "correction" else None,
        **facts,
    }


def drain(store, repo=None, limit=64) -> dict:
    """Claim a bounded batch, then compute without holding a delivery writer lock."""
    result = {"processed": 0, "pending": 0, "failed": 0}
    with store._ro() as conn:
        if not _installed(conn):
            return result
    params = {
        "repo": _repo(repo) if repo is not None else None,
        "format": _FORMAT,
        "limit": max(0, int(limit)),
    }
    token, batch = _claim(store, params)
    if not batch:
        with store._ro() as conn:
            result["pending"] = conn.execute(
                "SELECT COUNT(*) " + _PENDING, params
            ).fetchone()[0]
        return result
    completed = {}
    with store._ro() as conn:
        for event in batch:
            try:
                completed[event["event_id"]] = json.dumps(
                    _summarize(conn, event), allow_nan=False
                )
            except Exception:
                # Keep no raw exception message. The same immutable event can be retried.
                result["failed"] += 1
    with store._tx() as conn:
        now = time.time()
        for event in batch:
            eid = event["event_id"]
            if eid not in completed:
                conn.execute(
                    """UPDATE remember_leases SET failures=failures+1,deadline=0,token=NULL
                    WHERE event_id=? AND token=?""",
                    (eid, token),
                )
                continue
            result["processed"] += conn.execute(
                """INSERT INTO remember_summaries
                SELECT event_id,?,? FROM remember_leases
                WHERE event_id=? AND token=? AND deadline>?
                AND EXISTS(SELECT 1 FROM remember_projects WHERE repo=? AND enabled=1)
                AND NOT EXISTS(SELECT 1 FROM remember_summaries s WHERE s.event_id=remember_leases.event_id AND s.format=?)
                ON CONFLICT(event_id,format) DO NOTHING""",
                (_FORMAT, completed[eid], eid, token, now, event["repo"], _FORMAT),
            ).rowcount
            conn.execute(
                "DELETE FROM remember_leases WHERE event_id=? AND token=?", (eid, token)
            )
        result["pending"] = conn.execute(
            "SELECT COUNT(*) " + _PENDING, params
        ).fetchone()[0]
    return result


def history(store, repo) -> list[dict]:
    with store._ro() as conn:
        if not _installed(conn):
            return []
        return [
            json.loads(r[0])
            for r in conn.execute(
                """SELECT s.body FROM remember_events e
            JOIN remember_summaries s ON e.event_id=s.event_id
            WHERE e.repo=? AND s.format=? ORDER BY e.event_id""",
                (_repo(repo), _FORMAT),
            )
        ]


def legacy_summary(result: dict) -> dict:
    """Read one 2.x archive-run or state-finalize result without changing run lessons."""
    clue = {"format": _FORMAT, "disposition": "legacy_unbound", "independent": False}
    if (
        "change_id" in result
        and type(result.get("seq")) is int
        and type(result.get("ok")) is bool
    ):
        sha = str(result.get("archive_commit", ""))
        return {
            **clue,
            "kind": "archive",
            "seq": result["seq"],
            "status": "archived" if result["ok"] else "failed",
            "candidate_sha": sha if _SHA.fullmatch(sha) else None,
        }
    if result.get("final_status") in ("completed", "completed-with-issues"):
        counts = {
            key: result.get(key) for key in ("archived", "failed", "skipped", "total")
        }
        if all(type(v) is int and v >= 0 for v in counts.values()) and (
            counts["archived"] + counts["failed"] + counts["skipped"] == counts["total"]
        ):
            return {
                **clue,
                "kind": "finalize",
                "status": result["final_status"],
                **counts,
            }
    raise ValueError("unrecognized 2.x terminal result")


def _delivery(conn, row, event):
    """Require current, matching full acceptance, including surviving checkpoint ancestry."""
    gid = row["goal_id"]
    final, contract = json.loads(row["final_json"]), json.loads(row["contract_json"])
    facts = json.loads(event["facts"])
    sha = policy.working_sha(conn, gid)
    if (
        facts["attempt_id"] != final["attempt_id"]
        or facts["candidate_sha"] != sha
        or facts["result_digest"] != final["receipt"]["result_digest"]
        or facts["contract_digest"] != contract["contract_digest"]
    ):
        raise ValueError("stale delivery")
    series_store.validate_parent_evidence(
        conn, dict(row, contract=contract, final=final, working_sha=sha)
    )
    head = row["base_sha"]
    chain = {}
    for cp in conn.execute(
        """SELECT c.commit_sha,c.attempt_id,a.base_commit,a.candidate_commit,
            a.status,a.rejection_reason,c.receipt_json,a.oracle_receipt_json
            FROM checkpoints c JOIN attempts a ON c.goal_id=a.goal_id AND c.attempt_id=a.attempt_id
            WHERE c.goal_id=? ORDER BY c.rowid""",
        (gid,),
    ):
        if (
            cp["base_commit"] != head
            or cp["commit_sha"] != cp["candidate_commit"]
            or cp["status"] != "verified"
            or cp["rejection_reason"] is not None
            or cp["receipt_json"] != cp["oracle_receipt_json"]
        ):
            raise ValueError("invalid checkpoint chain")
        head = cp["commit_sha"]
        chain[cp["attempt_id"]] = head
    if head != sha:
        raise ValueError("missing checkpoint")
    return {
        "contract": contract,
        "chain": chain,
        "sha": sha,
        "digest": facts["result_digest"],
        "root": series_store.version_ids(conn, gid)[0],
    }


def _repair(conn, gid, tid, contract, ids, attempt):
    """A retry, timeout or model refusal alone cannot demonstrate a repair."""
    for old in conn.execute(
        """SELECT oracle_receipt_json,candidate_commit FROM attempts
            WHERE goal_id=? AND task_id=? AND status='rejected' AND base_commit=?
            AND candidate_commit != ? AND rowid < (SELECT rowid FROM attempts WHERE attempt_id=?)""",
        (
            gid,
            tid,
            attempt["base_commit"],
            attempt["candidate_commit"],
            attempt["attempt_id"],
        ),
    ):
        try:
            receipt = json.loads(old["oracle_receipt_json"])
            oracle.validate_receipt(
                contract,
                receipt,
                scope="stage",
                candidate_commit=old["candidate_commit"],
                scenario_ids=ids,
            )
            if receipt["passed"] is False:
                return receipt["result_digest"]
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return None


def _source(conn, event, delivery, pair):
    gid, tid = event["goal_id"], event["task_id"]
    facts, contract = json.loads(event["facts"]), delivery["contract"]
    aid = facts["attempt_id"]
    sha = delivery["chain"].get(aid)
    if (
        not sha
        or sha != facts["candidate_sha"]
        or sha == facts["base_sha"]
        or not facts["scenario_count"]
        or facts["contract_digest"] != contract["contract_digest"]
    ):
        return None
    row = conn.execute(
        """SELECT a.attempt_id,a.candidate_commit,a.base_commit,a.oracle_receipt_json,
            t.subject,t.description,t.scenario_ids_json,t.write_scopes_json
            FROM attempts a JOIN tasks t ON t.task_id=a.task_id AND t.goal_id=a.goal_id
            WHERE a.attempt_id=? AND a.goal_id=? AND a.task_id=? AND a.status='verified'
            AND a.rejection_reason IS NULL AND a.no_change=0 AND t.status='verified'
            AND t.revision=? AND t.kind='code'""",
        (aid, gid, tid, event["revision"]),
    ).fetchone()
    if not row or row["base_commit"] != facts["base_sha"]:
        return None
    ids = json.loads(row["scenario_ids_json"])
    task = dict(
        row, scenario_ids=ids, write_scopes=json.loads(row["write_scopes_json"])
    )
    method = method_for(task)
    paths = path_types(task)
    summary = json.loads(event["body"])
    receipt = json.loads(row["oracle_receipt_json"])
    if (
        not ids
        or not method
        or not paths
        or receipt.get("passed") is not True
        or summary.get("method") != method
        or summary.get("path_types") != paths
        or facts["result_digest"] != receipt["result_digest"]
    ):
        return None
    oracle.validate_receipt(
        contract, receipt, scope="stage", candidate_commit=sha, scenario_ids=ids
    )
    prior = _repair(conn, gid, tid, contract, ids, row)
    action = "verified-repair" if prior else "verified-change"
    if pair and pair["base_sha"] != row["base_commit"]:
        pair = None
    if pair:
        action = "verified-comparison"
    return {
        "source_id": policy.digest([event["repo"], delivery["root"], tid]),
        "goal_id": gid,
        "task_id": tid,
        "attempt_id": aid,
        "method": method,
        "action": action,
        "candidate_sha": sha,
        "delivery_sha": delivery["sha"],
        "role": "worker",
        "path_types": paths,
        "paired": bool(pair),
        "evidence_digest": policy.digest(
            [
                facts["contract_digest"],
                aid,
                facts["result_digest"],
                prior,
                delivery["digest"],
                pair,
                method,
                paths,
            ]
        ),
    }


def sources(conn, repo) -> list[dict]:
    """Re-read the proof in the caller's transaction. Never trust a summarized verdict."""
    if not enabled(conn, repo):
        return []
    root = _repo(repo)
    goals, blocked, vetoes, comparisons, stages = {}, set(), set(), [], []
    for e in conn.execute(
        """SELECT e.*,s.body,s.event_id IS NOT NULL AS ready FROM remember_events e
            LEFT JOIN remember_summaries s ON e.event_id=s.event_id AND s.format=?
            WHERE repo=? ORDER BY e.event_id""",
        (_FORMAT, root),
    ):
        gid = e["goal_id"]
        if e["kind"] == "goal" and e["status"] == "verified" and e["ready"]:
            goals[gid] = e
        elif e["kind"] == "task" and e["status"] == "verified" and e["ready"]:
            stages.append(e)
        elif e["kind"] == "correction":
            if e["status"] == "revoked":
                goals.pop(gid, None)
            elif e["status"] == "vetoed":
                vetoes.add(gid)
            elif e["status"] == "challenged":
                try:
                    facts = json.loads(e["facts"] or "{}")
                except (TypeError, ValueError):
                    continue
                if not isinstance(facts, dict):
                    continue
                b_sha_f = facts.get("base_sha")
                c_sha_f = facts.get("candidate_sha")
                if bool(facts.get("fixed") or facts.get("still_failing")) and isinstance(b_sha_f, str) and b_sha_f:
                    blocked.add(b_sha_f)
                if not facts.get("candidate_passed", True):
                    if isinstance(c_sha_f, str) and c_sha_f:
                        blocked.add(c_sha_f)
                elif (
                    bool(facts.get("fixed"))
                    and not bool(facts.get("regressed"))
                    and e["ready"]
                    and isinstance(b_sha_f, str)
                    and isinstance(c_sha_f, str)
                ):
                    comparisons.append((gid, facts))
    valid = {}
    for gid, event in goals.items():
        if gid in vetoes:
            continue
        row = conn.execute(
            """SELECT * FROM goals WHERE goal_id=? AND repo_root=?
            AND phase='verified' AND final_json IS NOT NULL AND contract_json IS NOT NULL""",
            (gid, root),
        ).fetchone()
        if row:
            try:
                valid[gid] = _delivery(conn, row, event)
            except (StoreError, AttributeError, KeyError, TypeError, ValueError):
                continue
    pairs = {}
    for gid, facts in comparisons:
        original = valid.get(gid)
        if (
            original
            and original["sha"] == facts["base_sha"]
            and original["contract"]["contract_digest"] == facts["contract_digest"]
            and facts["candidate_sha"] != facts["base_sha"]
            and facts["scenario_count"]
        ):
            pairs[facts["candidate_sha"]] = dict(
                facts, original_result=original["digest"]
            )
    accepted, seen = [], set()
    for event in stages:
        delivery = valid.get(event["goal_id"])
        if not delivery or delivery["sha"] in blocked:
            continue
        try:
            st_facts = json.loads(event["facts"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(st_facts, dict) or not isinstance(st_facts.get("attempt_id"), str):
            continue
        sha = delivery["chain"].get(st_facts["attempt_id"])
        if not sha or sha in blocked or sha in seen:
            continue
        try:
            item = _source(
                conn,
                event,
                delivery,
                pairs.get(sha) if sha == delivery["sha"] else None,
            )
        except (StoreError, AttributeError, KeyError, TypeError, ValueError):
            continue
        if item:
            accepted.append(item)
            seen.add(sha)
    return accepted
