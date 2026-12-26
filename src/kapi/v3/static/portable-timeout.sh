#!/usr/bin/env bash
# portable-timeout: 跨平台 timeout（GNU timeout / gtimeout / perl alarm 三级回退）
# 用法: portable-timeout SECONDS COMMAND [ARGS...]
# 退出码：透传子命令；超时 124；用法错误 2；命令不存在 127
set -u
if [ "$#" -lt 2 ]; then
  echo "usage: portable-timeout SECONDS COMMAND [ARGS...]" >&2
  exit 2
fi
if command -v timeout >/dev/null 2>&1; then
  exec timeout --kill-after=10 "$@"
elif command -v gtimeout >/dev/null 2>&1; then
  exec gtimeout --kill-after=10 "$@"
else
  exec perl -e '
    use strict; use warnings;
    use POSIX ":sys_wait_h";
    my $secs = shift @ARGV;
    my $pid = fork;
    die "fork: $!" unless defined $pid;
    if ($pid == 0) { exec { $ARGV[0] } @ARGV; exit 127; }
    my $timed_out = 0;
    local $SIG{ALRM} = sub {
      $timed_out = 1;
      kill "TERM", $pid;
      for (1..10) { sleep 1; last if waitpid($pid, WNOHANG) > 0; }
      if (waitpid($pid, WNOHANG) == 0) {
        kill "KILL", $pid;
        waitpid($pid, 0);
      }
      exit 124;
    };
    alarm $secs;
    waitpid $pid, 0;
    my $rc = $?;
    alarm 0;
    exit 124 if $timed_out;
    if ($rc & 127) { exit 128 + ($rc & 127); }
    exit ($rc >> 8);
  ' "$@"
fi
