#!/usr/bin/env bash
# VM별 libvirt 자동 시작·실행 상태를 node-exporter 지표 파일로 씀 (읽기만, VM 설정은 안 바꿈)
# 값은 /etc/default/jammy-vm-autostart: TEXTFILE_DIR(지표 폴더), JAMMY_VM_EXPECT_OFF(꺼져 있어도 정상인 VM, 공백 구분)
set -euo pipefail
out=${TEXTFILE_DIR:?TEXTFILE_DIR 없음}/jammy_vm_autostart.prom
host=$(hostname -s)
off=" ${JAMMY_VM_EXPECT_OFF:-} "
a=""; e=""; r=""
while read -r vm; do
  [ -n "$vm" ] || continue
  auto=0; virsh dominfo "$vm" | grep -qE '^Autostart:[[:space:]]+enable' && auto=1
  run=0;  [ "$(virsh domstate "$vm" 2>/dev/null)" = running ] && run=1
  exp=1;  case "$off" in *" $vm "*) exp=0;; esac
  a+=$(printf 'jammy_vm_autostart{host="%s",vm="%s"} %d' "$host" "$vm" "$auto")$'\n'
  e+=$(printf 'jammy_vm_autostart_expected{host="%s",vm="%s"} %d' "$host" "$vm" "$exp")$'\n'
  r+=$(printf 'jammy_vm_running{host="%s",vm="%s"} %d' "$host" "$vm" "$run")$'\n'
done < <(virsh list --all --name)
scratch=$(mktemp "${out}.XXXXXX")
trap 'rm -f "$scratch"' EXIT
{
  echo '# HELP jammy_vm_autostart 1 if libvirt autostart is enabled for the VM.'
  echo '# TYPE jammy_vm_autostart gauge'
  printf '%s' "$a"
  echo '# HELP jammy_vm_autostart_expected 1 if the VM must have autostart enabled (0 = expected off).'
  echo '# TYPE jammy_vm_autostart_expected gauge'
  printf '%s' "$e"
  echo '# HELP jammy_vm_running 1 if the VM is running.'
  echo '# TYPE jammy_vm_running gauge'
  printf '%s' "$r"
  echo '# HELP jammy_vm_autostart_check_timestamp_seconds Unix time of the last completed check.'
  echo '# TYPE jammy_vm_autostart_check_timestamp_seconds gauge'
  printf 'jammy_vm_autostart_check_timestamp_seconds{host="%s"} %s\n' "$host" "$(date +%s)"
} > "$scratch"
chmod 0644 "$scratch"
mv -f "$scratch" "$out"
