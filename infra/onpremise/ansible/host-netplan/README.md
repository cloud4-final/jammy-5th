# host-netplan

호스트 5대(jammy-main·a1·a2·b1·b2)의 netplan을 Ansible로 관리한다.
값은 12/1 현재 호스트 파일을 그대로 옮겼다 (지원 12/1 요청 기준).

| 호스트 | 관리 파일 | 바뀌는 것 |
|---|---|---|
| jammy-main, a1, a2 | 60-vm-bridges.yaml, 65-jammy-lan.yaml | bond0 ARP 감시 대상에 다른 두 호스트 VLAN30 주소 추가 (지원 12/1). apply 없이 sysfs로 바로 추가 |
| jammy-b1, b2 | 60-jammy-lan-b1/b2.yaml, 62-vm-bridges.yaml | 규칙 4900(to 10.21.0.0/16) 추가, VM 대역 경로를 networkd drop-in(b-vm-route.conf)에서 netplan으로 옮김 |

- 50-temp.yaml(B Wi-Fi 비상, 비밀번호 있음)은 관리하지 않는다. 12/18 B1·B2 wlo1에 `dhcp4-overrides: { use-dns: false, use-routes: true }`를 손으로 넣었다 (DNS는 유선만, Wi-Fi 기본 경로 metric 600은 유지). 다시 깔 때 같이 넣는다. 원본 백업 /root/50-temp.yaml.bak-1218
- rp_filter 2는 5대 모두 /etc/sysctl.d에 이미 있어서 건드리지 않는다.
- WireGuard 규칙(100·5000·4710·4720)과 Tailscale 규칙(5210~5270)은 netplan 밖이다. apply 뒤 지원이 확인·재시작.
- 파일 이름은 지금과 같다 (이름이 다르면 옛 파일과 겹침). 권한 0600, 바뀌면 원본 백업.
- apply는 `-e confirm_apply=true`가 있어야만 한다. A 3대(jammy-main·a1·a2)는 apply 금지이고, confirm_apply=true를 주면 플레이북이 파일을 쓰기 전에 멈춘다: bond 설정을 apply로 바꾸면 bond를 다시 만들어 전체가 끊길 수 있어서, 감시 대상만 sysfs로 바로 추가한다 (파일은 재부팅 대비).
- 규칙 5000은 netplan에 넣지 않는다 (wg2 우회 스크립트가 제어).

실행 (hosts/ 값 파일을 같이 준다, 호스트 하나씩):

    cd infra/onpremise/ansible/host-netplan
    ansible-playbook -i 'jammy-b1,' apply-host-netplan.yml -e @hosts/jammy-b1.yml --check --diff -K
    ansible-playbook -i 'jammy-b1,' apply-host-netplan.yml -e @hosts/jammy-b1.yml -e confirm_apply=true --diff -K
