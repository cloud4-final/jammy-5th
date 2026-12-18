# vm-autostart

본체(KVM 호스트)마다 5분 타이머로 VM별 libvirt 자동 시작·실행 상태를 읽어 node-exporter 지표 파일(`jammy_vm_autostart.prom`)로 씁니다. 읽기만 하고 VM 설정은 바꾸지 않습니다.

배경: 12/17 4층 main 본체 재부팅 시험에서 db-main VM 자동 시작이 꺼진 상태로 발견. 정전 뒤 주 DB가 안 켜질 수 있었는데 알려 주는 장치가 없었음.

| 서버 위치 | 내용 |
|---|---|
| `/usr/local/sbin/jammy-vm-autostart-check.sh` | 점검 스크립트 |
| `/etc/default/jammy-vm-autostart` | 지표 폴더, 꺼져 있어도 정상인 VM |
| `/etc/systemd/system/jammy-vm-autostart.{service,timer}` | 5분마다 실행 |

지표 (라벨 `host`, `vm`):

- `jammy_vm_autostart` 자동 시작 켜짐 1 / 꺼짐 0
- `jammy_vm_autostart_expected` 켜져 있어야 함 1 / 꺼져 있어도 정상 0
- `jammy_vm_running` 실행 중 1
- `jammy_vm_autostart_check_timestamp_seconds{host}` 마지막 점검 시각

꺼져 있어도 정상인 VM: jammy-a1 `airflow-restore-test`, jammy-b2 `js-b2`. 바꾸려면 플레이북의 `vma_expect_off`.

경보 규칙: `../../obs-alerts/vm-autostart.yml`. obs의 `/etc/vmalert/alerts/`에 넣는 것은 준혁.

적용 (한 대씩, A2 → main → A1, B 2대는 나중):

    ansible-playbook -i <인벤토리> apply-vm-autostart.yml -K -l jammy-a2 --check --diff
    ansible-playbook -i <인벤토리> apply-vm-autostart.yml -K -l jammy-a2 -e confirm_vm_autostart=true

인벤토리는 `onprem_a`·`onprem_b`·`onprem` 그룹이 있어야 합니다 (`../first-vm/inventory.example.ini` 형식).

되돌리기: 타이머 끄고 파일 4개와 지표 파일 삭제.
