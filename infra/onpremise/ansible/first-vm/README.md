# 온프레미스 VM 생성 코드

KVM·libvirt 기기에서 Ubuntu cloud image와 cloud-init으로 VM을 만드는 Ansible 플레이북입니다.
거점 A 기기 3대(jammy-main, jammy-a1, jammy-a2)와 거점 B 기기 2대(jammy-b1, jammy-b2)의 VM 20대 값이 들어 있습니다.
값은 2026-12-02에 기기에서 `virsh`·`lvs`로 조회한 실제 값입니다.

## 순서

1. 기기 준비: `../host-setup/prepare-kvm.yml` (KVM·libvirt 패키지)
2. VG 준비: 아래 "VG 준비" 절차 (디스크를 지우므로 코드로 하지 않음)
3. LV 준비: `prepare-lv.yml` (없는 LV만 만듦)
4. VM 생성: `create-vm-common.yml` (VM 1대씩)
5. 수신 VM LAN NIC: `../vm-lan-nic/` (app-a1·app-a2만)

## 파일 구성

- create-vm-common.yml: VM 1대를 만드는 플레이북
- prepare-lv.yml: VM 추가 디스크용 LV를 만드는 플레이북
- host_vars/<기기>.yml: 기기별 값 (기기 이름, 저장 장치, 이미지 경로와 SHA-256, 폴더, VM 계정, DNS, VG·LV 목록). 자동으로 읽습니다.
- vms/<기기>/<vm>.yml: VM별 값 (이름, CPU, 메모리, 디스크, 브리지, IP, 게이트웨이, MAC, 추가 디스크, 파일 이름, 자동 시작). 실행할 때 지정합니다.
- vm-vars.yml: 변수 설명용 예시 (플레이북은 읽지 않음)
- templates/: cloud-init 설정 틀 (user-data, network-config, meta-data)
- inventory.example.ini: 인벤토리 예시. 실제 inventory.ini는 Git에 올리지 않습니다.

## VM 목록

| 기기 | VM | CPU / 메모리 | 추가 디스크 | 비고 |
|---|---|---|---|---|
| jammy-main | cp-main, app-main, js-main, db-main, s3-main, infra-main | 2/4G, 4/12G, 2/12G, 4/12G, 2/4G, 2/4G | js-main: js, db-main: pg-data, s3-main: s3-test | |
| jammy-a1 | cp-a1, app-a1, js-a1, db-a1, infra-a1 | 2/4G, 4/6G, 2/8G, 2/8G, 2/3G | app-a1: buffer, js-a1: js, db-a1: pg-data | app-a1 LAN NIC는 vm-lan-nic |
| jammy-a2 | cp-a2, app-a2, js-a2, db-a2, infra-a2 | 2/4G, 4/6G, 2/8G, 2/8G, 2/3G | app-a2: buffer, js-a2: js, db-a2: pg-data | app-a2 LAN NIC는 vm-lan-nic |
| jammy-b1 | app-b1, js-b1, db-b1, infra-b1 | 6/14G, 2/4G, 2/6G, 2/4G | js-b1: js, db-b1: pg-data | |
| jammy-b2 | cp-b2, app-b2, db-b2, js-b2 | 2/4G, 4/8G, 4/12G, 2/4G | db-b2: pg-data, js-b2: buffer | js-b2는 평소 꺼 둠 |

이름만 바꾼 기존 VM(cp-main, app-main, js-main, db-main, cp-a1, app-a1, db-a1, cp-a2, app-a2)은 디스크·seed 파일이 옛 이름이라 `vm_file_name`에 옛 이름을 적었습니다.

## VG 준비 (손으로)

`pvcreate`·`vgcreate`는 디스크를 지우므로 코드로 하지 않습니다. 새 기기에서만, 장치 이름을 `lsblk`로 두 번 확인한 뒤 합니다.

    sudo pvcreate /dev/<빈 파티션>
    sudo vgcreate vg-fast /dev/<빈 파티션>

12/2 기준 5대 모두 `/dev/nvme0n1p6` 이 vg-fast입니다.

## 실행

0. WSL에 `~/.ssh/id_ed25519.pub`가 있어야 합니다. 없으면 `ssh-keygen -t ed25519`로 먼저 만듭니다.
1. inventory.example.ini를 inventory.ini로 복사하고 기기 주소를 넣습니다.
2. LV 확인: `ansible-playbook -i inventory.ini prepare-lv.yml -K -l <기기> --check --diff`
   - 있는 기기에서는 changed=0 이어야 합니다. 만들 때는 `--check --diff` 대신 `-e confirm_lv_create=true`.
   - `community.general` 컬렉션이 필요합니다 (`ansible-galaxy collection install community.general`).
3. VM 미리 보기: `ansible-playbook -i inventory.ini create-vm-common.yml -K -l <기기> -e @vms/<기기>/<새 VM>.yml --check`
   - 이미 만든 VM의 파일로 실행하면 기존 VM 검사에서 멈춥니다. 새로 만들 VM 파일로 미리 봅니다.
4. VM 생성: 같은 명령에서 --check 대신 -e confirm_vm_create=true 를 붙입니다.

## 안전장치

- confirm_vm_create=true / confirm_lv_create=true 없이는 만들지 않고, 한 번에 기기 한 대에만 실행합니다.
- 기기 이름, VM 저장소 파티션, 기본 이미지 SHA-256을 확인합니다.
- 같은 이름의 VM, 디스크, seed, 작업 폴더가 있으면 멈춥니다.
- 추가 디스크는 블록 장치인지, 다른 VM(실행 중·다음 부팅 설정 모두)이 같은 장치를 쓰고 있는지 장치 번호로 확인한 뒤 연결합니다.
- LV는 없을 때만 만들고 줄이지 않습니다. VG가 없으면 멈춥니다.
- vm_autostart: false인 VM(js-b2)은 cloud-init 첫 초기화가 끝나면 스스로 꺼지고, 자동 시작에서도 제외합니다.
- WSL의 공개 키만 읽고 개인 키는 읽지 않습니다.

## VM 추가

vms/<기기>/ 의 파일 하나를 복사해 이름, IP, MAC, 사양을 바꿉니다. 새 VM에는 vm_file_name을 적지 않습니다.
MAC은 52:54:00 뒤에 IP 끝 세 자리를 16진수로 붙입니다. (예: 10.11.11.1 → 52:54:00:0b:0b:01)
추가 디스크는 host_vars의 vm_lvs에 LV를 적고 prepare-lv.yml로 만든 뒤 vm_extra_disks에 경로를 적습니다.

## 검증 범위

- 2026-11-17 거점 A VM 생성, 11-23 거점 B VM 생성에 이 코드를 썼습니다. 기기 재부팅 후 자동 시작, 인터넷 접속, 추가 디스크 연결을 확인했습니다.
- s3-main, js-a2, db-a2, js-b2 변수와 LV 목록은 12/2 조회 값으로 새로 적었습니다.
- cloud-init 설정에서 VM 사용자에게 비밀번호 없는 sudo 권한을 줍니다. 팀 정책과 맞는지 확인이 필요합니다.
