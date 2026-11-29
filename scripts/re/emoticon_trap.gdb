set pagination off
set confirm off
set debuginfod enabled off
set auto-solib-add off
set print thread-events off
set sysroot /
set language c
file /opt/wechat-universal/wechat
attach PID
source scripts/re/emoticon_trap.py
detach
quit
