# KVM·libvirt 기기 준비

온프레미스 Ubuntu 기기에 KVM·libvirt와 VM 생성에 필요한 패키지를 설치하는 Ansible 플레이북입니다.
VM 생성(`../first-vm/`)의 0단계입니다.

## 파일 구성

- `prepare-kvm.yml`: KVM·libvirt 관련 패키지 설치 (qemu-kvm, libvirt-daemon-system, libvirt-clients, virtinst, cloud-image-utils, cpu-checker, python3-lxml)

## 실행

`../first-vm/inventory.ini`의 `onprem` 그룹(onprem_a + onprem_b)을 씁니다.

    ansible-playbook -i ../first-vm/inventory.ini prepare-kvm.yml -K -l <기기> --check --diff

이미 설치된 기기에서는 changed=0 이어야 합니다.

## 검증 범위

- 새 기기에서 처음부터 설치하는 시험은 하지 않았습니다.
