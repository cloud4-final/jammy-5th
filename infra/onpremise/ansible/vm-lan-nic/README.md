# vm-lan-nic

수신기 VM(app-a1·app-a2)에 LAN NIC(br-v10·br-v20)를 붙이고, VM 안 netplan·LAN 방화벽을 설정한다.
요청: 손지원 12/1 정정본 (주소·VIP·방화벽).

| VM | eth-v10 (br-v10) | eth-v20 (br-v20) |
|---|---|---|
| app-a1 | 192.168.10.22/24 | 192.168.20.22/24 |
| app-a2 | 192.168.10.23/24 | 192.168.20.23/24 |

- 새 NIC: 주소만, gateway 없음. 기본 경로·DB·k3s는 br-svc 유지
- cloud-init 네트워크 설정 끔 (`/etc/cloud/cloud.cfg.d/99-disable-network-config.cfg`)
- LAN NIC 방화벽: `inet jammy_lan` 테이블만 사용 (UDP 51820·51821, ICMP, 두 VM 사이 VRRP 허용 / 나머지 차단, forward도 차단)
- nftables.service는 쓰지 않음 (기본 설정의 flush ruleset이 k3s 규칙을 지움). `jammy-lan-fw.service`로 이 테이블만 올림
- VIP1 192.168.10.10·VIP2 192.168.20.10은 netplan에 넣지 않고 keepalived가 붙인다 (아래 apply-vip.yml). netplan에 넣으면 재부팅 때 두 VM에 같이 생길 수 있다

실행 (a1 먼저 확인 후 a2):

    ansible-playbook -i 'jammy-a1,app-a1,' add-lan-nic.yml -e @vms/jammy-a1/app-a1.yml -e confirm_nic_add=true -K
    ansible-playbook -i 'jammy-a2,app-a2,' add-lan-nic.yml -e @vms/jammy-a2/app-a2.yml -e confirm_nic_add=true -K

## wg-in 입구 표 (apply-wgin-fw.yml, 12/18 추가)

다정 jammy-load(10.100.7.1)에서 wg-in 터널로 들어오는 계량 입구. 12/22부터 두 VM이 두 터널을 모두 켜 두고, VIP를 가진 VM이 받는다.

| 터널 | 접속 주소 | 평소 받는 VM | 입구 주소 | 표시(mark)·경로표 | 받는 포트 |
|---|---|---|---|---|---|
| wg-in1 (UDP 51820) | VIP1 | app-a1 | 10.100.7.10 | 0x71 · table 71 | 31801 |
| wg-in2 (UDP 51821) | VIP2 | app-a2 | 10.100.7.20 | 0x72 · table 72 | 31802 |

- `inet jammy_wgin` 표: 새 연결에 표시를 붙여 응답이 들어온 wg-in으로 나가게 하고, 포트·ICMP·그 밖을 카운터로 센다. 차단은 하지 않는다. MSS 1240 고정
- wg-in 설정 파일은 키 때문에 배포하지 않는다. 사본은 `../../hosts/app-a1/wireguard/`, `../../hosts/app-a2/wireguard/`

미리보기 → 적용 (한 대씩):

    ansible-playbook -i 'app-a1,' apply-wgin-fw.yml -e @vms/jammy-a1/app-a1.yml -K --check --diff
    ansible-playbook -i 'app-a1,' apply-wgin-fw.yml -e @vms/jammy-a1/app-a1.yml -K -e confirm_wgin_fw=true

## VIP 자동 이동 (apply-vip.yml, 12/22 추가)

| VIP | 주 (150) | 예비 (100) | VRID |
|---|---|---|---|
| VIP1 192.168.10.10 | app-a1 | app-a2 | 51 |
| VIP2 192.168.20.10 | app-a2 | app-a1 | 52 |

- keepalived 유니캐스트 VRRP. 주 VM이 돌아오면 30초 뒤 VIP를 되찾는다
- 검사(`chk-wgin.sh`): wg-in이 켜져 있고 자기 NodePort가 HTTP로 응답하는지 3초마다 본다. 양쪽 모두 실패하면 주 VM이 유지한다
- `inet jammy_vip` 표: VIP가 아닌 주소로 나가는 wg-in 패킷을 막는다. 없으면 송신기가 VM 주소로 따라붙어 VIP가 옮겨 가도 쫓아오지 못한다
- 12/22 시험 (app-a2 keepalived 정상 종료): 입구 2 중단 이동 약 14초, 원복 약 11초. 대부분 송신기 WireGuard 재연결 시간
- 되돌리기: `systemctl stop keepalived` 뒤 주 VM에 `ip addr replace <VIP>/24 dev <NIC>`

미리보기 → 적용 (한 대씩):

    ansible-playbook -i 'app-a1,' apply-vip.yml -e @vms/jammy-a1/app-a1.yml -K --check --diff
    ansible-playbook -i 'app-a1,' apply-vip.yml -e @vms/jammy-a1/app-a1.yml -K -e confirm_vip=true
