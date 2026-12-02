# vm-lan-nic

수신기 VM(app-a1·app-a2)에 LAN NIC(br-v10·br-v20)를 붙이고, VM 안 netplan·LAN 방화벽을 설정한다.
요청: 손지원 12/1 정정본 (주소·VIP·방화벽).

| VM | eth-v10 (br-v10) | eth-v20 (br-v20) |
|---|---|---|
| app-a1 | 192.168.10.22/24 + 192.168.10.10/24 (VIP1) | 192.168.20.22/24 |
| app-a2 | 192.168.10.23/24 | 192.168.20.23/24 + 192.168.20.10/24 (VIP2) |

- 새 NIC: 주소만, gateway 없음. 기본 경로·DB·k3s는 br-svc 유지
- cloud-init 네트워크 설정 끔 (`/etc/cloud/cloud.cfg.d/99-disable-network-config.cfg`)
- LAN NIC 방화벽: `inet jammy_lan` 테이블만 사용 (UDP 51820·51821, ICMP 허용 / 나머지 차단, forward도 차단)
- nftables.service는 쓰지 않음 (기본 설정의 flush ruleset이 k3s 규칙을 지움). `jammy-lan-fw.service`로 이 테이블만 올림
- keepalived(떠다니는 VIP)는 후속 F2

실행 (a1 먼저 확인 후 a2):

    ansible-playbook -i 'jammy-a1,app-a1,' add-lan-nic.yml -e @vms/jammy-a1/app-a1.yml -e confirm_nic_add=true -K
    ansible-playbook -i 'jammy-a2,app-a2,' add-lan-nic.yml -e @vms/jammy-a2/app-a2.yml -e confirm_nic_add=true -K
