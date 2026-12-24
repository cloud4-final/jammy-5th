# AWS 운영 인수 runbook

홍석현이 인증서 갱신부터 AWS 기능 활성화까지 순서대로 실행한다. CA 보유자, 거점 운영자와 AWS 작업 일정을 먼저 맞춘다.

## 0. PR merge 순서

jammy-5th PR을 #219, #220, #221, #222, AWS 사업자 포털 PR(relay, CloudFront, 공개 상태) 순서로 하나씩 merge한다. #223, #224, #225, #226은 대체됐으므로 merge하지 않는다.

- merge 전에 해당 PR의 base가 `main`인지 확인한다. 앞 PR을 merge하면 head branch가 삭제되고 다음 PR의 base가 `main`으로 바뀐다. base가 `main`이 아니면 merge하지 않는다.
- **Create a merge commit**을 사용한다. squash merge는 다음 PR에 중복 commit과 충돌을 만든다.
- merge는 apply를 실행하지 않는다.

### 적용 순서

1. 인증서와 작업 입력 준비(§1, §2).
2. 비용 경보, files 보존, 원본 사본, B 게시자(§3~§5).
3. `portal_foundation_enabled` 적용, secret 값 입력, A 거점 게시 확인.
4. app image digest를 기록하고 `portal_web_enabled` 적용. origin 인증서, `portal.jammy.cloud`, SSE를 확인한다.
5. 부하 시험 뒤 `public_status_enabled` 적용.
6. live 게시 확인 뒤 `site_stop_alarm_enabled` 적용(§8).

### 홍석현 수동 입력

| 입력 | 위치 |
|---|---|
| `site_public_cidrs`, `alert_email`, `slack_team_id`, `slack_channel_id` | `infra/aws/terraform.tfvars` |
| 기능 flag, `portal_tenant_ids`, `portal_web_image` | `infra/aws/terraform.tfvars` |
| 선택: `portal_plants_enabled`, `relay_count`, `restore_test_volume_gib`, `restore_test_cipher_kms_key_arn` | `infra/aws/terraform.tfvars` |
| `jammy/portal-users`, 선택 `jammy/portal-plants` 값 | `aws secretsmanager put-secret-value` |
| SNS 구독 확인(`jammy-alerts`, `us-east-1` healthz topic) | 수신 메일 |

### rollback

- 포털: `portal_web_enabled=false`를 적용한다. 거점 화면과 지시 제어 경로는 영향이 없다.
- image: `portal_web_image`를 이전 digest로 되돌려 적용하고 relay에서 `relay-apply`를 실행한다.
- 원본 사본: 거점 SOPS에서 archiver secondary를 끈다.

## 1. replayer-b 인증서 갱신

2026-12-29 만료 전에 별도 작업 창에서 수행한다. 같은 CA와 `CN=replayer-b`를 유지하면 `jammy-replayer-b` IAM role이나 Roles Anywhere trust anchor를 변경할 필요가 없다.

1. CA 보유자는 보안 작업 디렉터리에서 새 개인키와 CSR을 만들고, 기존 JAMMY CA로 X.509 v3 클라이언트 인증서를 발급한다. 인증서에 `basicConstraints=critical,CA:FALSE`, `keyUsage=critical,digitalSignature`, `extendedKeyUsage=clientAuth`를 적용한다. 개인키와 CSR을 공유 저장소에 올리지 않는다.
   ```sh
   umask 077
   openssl req -new -newkey rsa:2048 -nodes -keyout tls.key -out tls.csr -subj "/CN=replayer-b"
   printf '%s\n' 'basicConstraints=critical,CA:FALSE' 'keyUsage=critical,digitalSignature' 'extendedKeyUsage=clientAuth' > client.ext
   openssl x509 -req -in tls.csr -CA <jammy-5th>/infra/aws/files/jammy-ca.crt -CAkey <CA 개인키 경로> \
     -set_serial "0x$(openssl rand -hex 16)" -days <유효 일수> -sha256 -extfile client.ext -out tls.crt
   ```

   다른 인증서는 `CN`만 바꿔 같은 명령을 쓴다.
2. 새 인증서의 CN·만료·chain을 확인한다. 인증서와 개인키에서 추출한 공개키 해시가 같은지도 비교한다.

   ```sh
   openssl x509 -in tls.crt -noout -subject -enddate -text
   openssl verify -purpose sslclient -CAfile infra/aws/files/jammy-ca.crt tls.crt
   openssl x509 -in tls.crt -pubkey -noout | openssl dgst -sha256
   openssl pkey -in tls.key -pubout | openssl dgst -sha256
   ```

3. Kubernetes 담당자는 B context를 확인하고 `jammy` namespace의 기존 `jammy-replayer-b-cert` Secret에서 `tls.crt`와 `tls.key`를 함께 갱신한다. 원본이 GitOps 관리 대상이면 승인된 원본에도 반영한다. 갱신 전에 기존 `tls.crt`와 `tls.key`를 권한을 제한한 별도 디렉터리에 보관하고, 새 인증서 발급은 빈 디렉터리에서 실행해 기존 파일을 덮어쓰지 않는다. 다음 정상 Job에서 AWS lease 읽기 성공을 확인한다. 기존 인증서가 유효하면 실패 시 보관된 기존 쌍으로 되돌린다.
4. 같은 CA의 다른 인증서도 만료일을 점검한다. 이후 발급 대상은 `CN=archiver-a`, `CN=portal-publisher-a`, `CN=portal-publisher-b`이며 각각 별도 개인키와 Secret을 쓴다.

## 2. AWS 작업 준비

- AWS 담당자는 `infra/aws`의 기존 S3 backend 접근과 서비스별 조회·생성 권한, 작업에 필요한 `iam:PassRole` 및 SSM Run Command 권한을 확인한다. SCP 제한을 함께 확인한다.
- `terraform -chdir=infra/aws init` 후 승인된 운영 비밀 없는 입력을 적용 대상과 공유 state의 CI plan에 같이 공급한다. 인증 파일과 실제 비밀값은 Terraform 입력이나 state에 저장하지 않는다.
- apply 입력은 `infra/aws/terraform.tfvars`에 저장한다. 이 파일은 gitignore 대상이며 commit하지 않는다. 아래 네 변수는 기본값이 없다. 값은 현재 state에 적용된 값(CI secret `SITE_PUBLIC_CIDRS`, `ALERT_EMAIL`, `SLACK_TEAM_ID`, `SLACK_CHANNEL_ID`)과 같아야 한다. 이후 절의 flag와 입력도 이 파일에 누적한다.

  ```hcl
  site_public_cidrs = ["<거점 공인 IP>/32"]
  alert_email       = "<email>"
  slack_team_id     = "<team id>"
  slack_channel_id  = "<channel id>"
  ```

- apply는 저장한 plan으로 실행한다. 이 runbook의 AWS CLI 명령은 서울 리전을 쓴다.

  ```sh
  export AWS_DEFAULT_REGION=ap-northeast-2
  terraform -chdir=infra/aws init
  terraform -chdir=infra/aws plan -out=aws-ready.plan
  terraform -chdir=infra/aws show aws-ready.plan   # 교체·삭제를 확인한 뒤에만 apply한다
  terraform -chdir=infra/aws apply aws-ready.plan
  ```
- apply할 때마다 repository variable `AWS_READY_PLAN_TFVARS`를 갱신한다. `terraform-plan` CI는 이 JSON만 기본값 위에 덮어쓴다. 비어 있으면 `{}`를 쓰므로, 갱신하지 않으면 켠 기능의 삭제를 계획하고 삭제 감지가 이후 terraform PR을 모두 실패시킨다.
  - `infra/aws/terraform.tfvars`에서 위 네 변수를 뺀 나머지를 모두 JSON object로 옮긴다. 비밀값은 넣지 않는다.

  ```sh
  cat > aws-ready-plan.json <<'JSON'
  {
    "aws_cost_guard_enabled": true,
    "portal_foundation_enabled": true,
    "portal_tenant_ids": ["<tenant_id>"]
  }
  JSON
  jq -e 'type == "object"' aws-ready-plan.json
  gh variable set AWS_READY_PLAN_TFVARS -R cloud4-final/jammy-5th < aws-ready-plan.json
  gh variable get AWS_READY_PLAN_TFVARS -R cloud4-final/jammy-5th
  ```

  - 위 JSON은 예시다. 적용한 값만 누적한다. flag를 끄거나 값을 되돌려 apply한 뒤에도 같은 방식으로 갱신한다.
- PR의 plan과 실제 작업 창의 plan에서 교체·삭제를 확인한다. 기능이 이미 활성화된 state라면 기본값으로 되돌아간 plan을 승인하지 않는다. `terraform apply`와 거점 반영은 각각 권한이 있는 운영자가 수행한다.

## 3. 비용 경보와 files 보존

1. 수신자에게 `jammy-alerts` SNS 이메일 구독 확인을 받고, AWS Budget 메일도 실제로 받는지 확인한다. 비용 경보를 열 때 `aws_cost_guard_enabled=true`를 적용한다. 기본 한도는 월 USD 138, bucket 다운로드 50 GiB/일이다. `BytesDownloaded`는 청구 egress와 별개이고, 유료 S3 request metric을 사용하며 지표가 누락되면 이 알람은 정상으로 처리된다. 하루 단위 집계의 평가 지연을 감안한다.
2. #218 담당자와 `portal-reports/settlement/` 및 원본의 복구 창을 확인한 뒤 `files_lifecycle_enabled=true`를 적용한다. `get-bucket-lifecycle-configuration`에서 `jammy-meter/`의 noncurrent 1일과 delete marker 정리(`portal-reports/`의 이전 버전은 보존), bucket 전체의 미완료 멀티파트 7일, `jammy-meter/`의 128 KiB 이상 객체 30일 전환, `jammy-meter/jammy-a/raw/`의 180일 만료를 확인한다. `raw-late/`, `sealed/`, `jammy-meter/jammy-b/`의 B1 시험 객체는 만료 대상이 아니다. A 원본 사본은 S3 Deep Archive에 저장하므로 B1이 직접 읽을 수 없고 복원 요청이 필요하다. 전환량은 실제 객체 크기 분포로 산정한다.
3. 롤백은 해당 flag를 끄고 승인된 plan을 적용한다. 이미 만료된 버전은 복구할 수 없으며, 이미 전환된 객체의 클래스는 자동 복구되지 않는다.

`monthly_budget_usd`는 portal만이 아니라 AWS 계정 전체 비용의 월 한도다. 기본 138(약 20만원)은 기존 약 47, 원본 사본 약 68(평균 2 MB/s, 범위 1~4), 사업자 포털 약 20의 합이며 모두 **추정**이다. 실제 Cost Explorer 값을 확인해 조정한다.

## 4. A 원본 사본 준비

1. `terraform output`에서 `rolesanywhere_trust_anchor_arn`, `archiver_rolesanywhere_profile_arn`, `archiver_a_role_arn`을 거점 담당자에게 전달한다. IAM 리소스와 CA는 기존 것을 쓴다. `CN=archiver-a` 인증서를 §1 방식으로 발급하고 A에 `jammy-archiver-a-cert`를 준비한다. §6.2의 chart pin 승격을 먼저 한다.
2. 활성화 전에 격리 JetStream에서 secondary 한도 4 KiB와 잘못된 AWS credential로 테스트한다. 포화 전 primary ACK, 포화 뒤 ACK 정지, credential 복구 후 drain과 ACK 재개를 확인한다. stream을 생성할 수 없어 기동이 막히는 경우도 시험한다.
3. 운영 JetStream에서 stream별 replica·예약량을 확인한다. 3 replica의 256 MiB 예약과 backlog age/count 경보를 준비하고 승인된 창에서 A SOPS values를 적용한다. `jammy-hybrid-files-2026`의 `jammy-meter/jammy-a/`와 `storageClass: DEEP_ARCHIVE`를 지정한다. `jammy_archiver_secondary_uploads{result="ok"}`, `jammy_archiver_secondary_backlog_messages`와 객체 SHA-256 metadata를 manifest와 대조한다.
4. 롤백은 SOPS에서 secondary를 비활성화하고 primary ACK를 확인한다. 기존 secondary stream을 보존하고 마지막 성공 객체 및 manifest를 기준으로 누락 구간을 재복제한다.

## 5. B 게시자와 repo3 복구 시험

1. B 게시자 선행 조건은 §6을 따른다. B의 AWS 단독 Deployment를 평시 0으로 둔다. 승격 때 `b2-promote.sh`가 해당 Deployment가 있으면 1로 올린다. 게시자가 준비되지 않아도 DB 승격과 지시 경로 확인은 이어진다. A 복귀 때 `a-failback.sh switchover`가 B 게시자를 명시적으로 0으로 내린 뒤 Pod가 없어졌는지 확인한다. `flux-resume` 전에도 0 상태를 확인한다.
2. repo3 `s3://jammy-hybrid-backup-2026/pgbackrest/jammy/`의 복원 크기, 서울 리전 Spot 서비스 연결 역할과 가용량, SSM `/jammy/pgbackrest/cipher-pass` 존재를 확인한다. 사용자 관리 KMS 키로 암호화했으면 해당 ARN과 key policy를 준비한다. 암호 값은 작업 기록에 출력하지 않는다.
3. `restore_test_enabled=true` 및 충분한 `restore_test_volume_gib`로 인프라만 반영한다. `restore_test_schedule_enabled=false`를 유지한다. `terraform output -json restore_test_launch_template`의 ID와 숫자 version으로 같은 AWS 계정에서 격리 EC2를 1회 실행한다. Scheduler 인증과 Spot 실행을 별도로 검증하려면 같은 schedule group·role·고정 version을 사용하는 일회성 Scheduler를 만든다.
   ```sh
   read -r LT_ID LT_VERSION < <(terraform -chdir=infra/aws output -json restore_test_launch_template | jq -r '"\(.id) \(.version)"')
   aws ec2 run-instances --region ap-northeast-2 --count 1 \
     --launch-template "LaunchTemplateId=$LT_ID,Version=$LT_VERSION"
   ```
4. CloudWatch Logs `/jammy/jammy-repo3-restore-test`에서 `stage=complete exit=0`과 복원 데이터 lag, Slack의 결과 카드, EC2 terminated 상태와 EBS 삭제를 확인한다. Scheduler의 `TargetErrorCount`는 Spot 용량 부족 등 시작 전 실패를 경보한다. 부팅이 완료되지 않은 실행은 EC2 콘솔 로그와 watchdog 기록으로 확인한다. OS 종료 타이머는 60분이며 watchdog이 5분 주기로 초과 인스턴스를 종료한다. 월별 로그·알림의 누락은 운영자가 대조한다.
5. 일회 검증 뒤에만 `restore_test_schedule_enabled=true`를 적용한다. 매월 1일 03:00 KST 실행이다. 롤백은 우선 schedule을 끄고 시험 인스턴스와 디스크 종료를 확인한 뒤 필요한 경우 `restore_test_enabled=false`를 적용한다. 로그 보존이 필요하면 제거 전 내보낸다.

## 6. 사업자 포털 foundation, 게시, relay

1. 운영 tenant ID를 `portal_tenant_ids`에 기록하고 `portal_foundation_enabled=true`를 적용한다. `portal/<tenant>/1m/`만 7일 뒤 만료되고 `latest.json`은 유지된다. `portal_publisher_role_arns`, `portal_publisher_profile_arn`과 trust anchor ARN을 거점 담당자에게 전달한다.
   ```hcl
   portal_tenant_ids         = ["<tenant_id>"]
   portal_foundation_enabled = true
   ```
2. 게시 전에 app PR #138, #143, #144가 `main`에 merge되고 `portal-publisher`, `portal-web` image가 발행됐는지 확인한다. 5초 게시는 #143 이후 image에만 있다. 그다음 chart pin을 승격한다. jammy-k8s #143을 merge해도 `clusters/site-{a,b}/jammy-platform/source.yaml`의 `ref.commit`이 `af11265`이면 live에는 새 chart가 반영되지 않는다. 클러스터 담당자는 두 파일의 `ref.commit`을 #143 merge commit의 전체 SHA로 올리는 PR을 만들어 merge하고, `kubectl -n flux-system get gitrepository jammy-platform-chart -o jsonpath='{.status.artifact.revision}'`이 새 SHA인지 A/B에서 확인한다. §4의 원본 사본도 이 단계가 선행 조건이다. 롤백은 pin을 `af1126516027d16336717a6ed9fcc95a473be21f`로 되돌린다.
3. CA 보유자는 §1과 같은 방식으로 A/B 게시자 인증서를 발급한다. 클러스터 담당자는 A/B Secret과 SOPS values에 ARN, Roles Anywhere profile, 새 `portal-publisher` image digest를 반영하고 `PORTAL_LIVE_INTERVAL_SECONDS: "5"`를 켠다. `portal/_live/now.json.gz`의 `LastModified`가 5초 간격으로 갱신되는지 확인한다. B AWS 단독 모드는 평시 replicas 0을 유지한다.
4. `jammy/portal-users`에 운영 계정과 tenant 매핑을 넣는다. 설비 매핑을 쓸 때만 `portal_plants_enabled=true`로 이름을 만든 뒤 `jammy/portal-plants`를 넣는다. username에는 `:`를 쓸 수 없고 좌표는 위도 33.0~38.7, 경도 125.6~129.8 안이어야 한다.

   ```sh
   # portal-users.json  {"<user>":{"password":"<pw>","tenant_id":"<tenant_id>"}}
   # portal-plants.json {"<asset_id>":{"name":"<name>","lat":<lat>,"lon":<lon>}}
   aws secretsmanager put-secret-value --secret-id jammy/portal-users --secret-string file://portal-users.json
   aws secretsmanager put-secret-value --secret-id jammy/portal-plants --secret-string file://portal-plants.json
   ```
5. 선행 app PR(publisher live 게시, portal-web `/events`·`/now`)이 `main`에 merge되고 image가 발행된 뒤 digest를 기록한다. `docker buildx imagetools inspect ghcr.io/cloud4-final/jammy-application/portal-web:<tag>`의 최상위 `Digest`를 쓴다(multi-arch index, relay는 arm64를 pull한다).
   ```hcl
   portal_web_image   = "ghcr.io/cloud4-final/jammy-application/portal-web@sha256:<digest>"
   portal_web_enabled = true
   ```
6. 적용 전 확인: `jammy.cloud` NS 위임, `portal.jammy.cloud`·`portal-origin.jammy.cloud` 미사용, `jammy-alerts` 구독. 첫 적용 때 `us-east-1`의 `jammy-portal-relay-healthz` SNS 구독 확인 메일을 수락한다.
7. 검증:
   ```sh
   curl -sS -o /dev/null -w '%{http_code}\n' https://portal.jammy.cloud/healthz          # 200
   curl -sS -o /dev/null -w '%{http_code}\n' -H 'Accept: text/html' https://portal.jammy.cloud/   # 로그인 화면이 있는 image 200, 이전 image 401
   curl -sS -u <user> -N --max-time 20 https://portal.jammy.cloud/events                  # live event 수신
   curl -sS -m 5 https://portal-origin.jammy.cloud/healthz                               # timeout (CloudFront만 허용)
   ```
   브라우저(Safari 포함)에서 로그인, tenant 분리, 5초 갱신, history, report를 확인한다. origin 확인은 SSM Session Manager에서 `journalctl -u cloud-final`, `certbot certificates`, `systemctl list-timers certbot.timer relay-health.timer`로 한다.
8. image 배포와 rollback: `portal_web_image`를 바꿔 적용한 뒤 tag 대상으로 `relay-apply`를 실행한다. 새 image의 `/healthz`가 실패하면 `relay-apply`는 직전 image를 다시 띄우고 실패로 끝난다. 이때도 SSM parameter는 새 digest이므로 이전 digest로 되돌려 적용해야 교체 instance가 같은 image를 쓴다. rollback은 이전 digest로 같은 절차를 쓴다.
   ```sh
   aws ssm send-command --region ap-northeast-2 --document-name AWS-RunShellScript \
     --targets Key=tag:Role,Values=portal-relay --max-concurrency 1 --max-errors 0 \
     --parameters 'commands=["sudo /usr/local/bin/relay-apply"]'
   ```
9. 자동 교체: relay는 `min=max=1` Auto Scaling group이다. EC2 상태 검사 실패, 또는 `/healthz`가 30초 간격으로 4회 연속 실패하면 교체한다(기동 후 10분은 유예). EIP 연결, package 설치, 인증서 발급이 실패한 instance는 15분 뒤 스스로 종료되고 교체된다. 새 instance는 EIP를 다시 연결하고 `jammy/portal-origin-tls-<zone>`의 인증서를 재사용하므로 Let's Encrypt 재발급이 없다. 적용 뒤 1회 교체를 시험한다.
   ```sh
   aws autoscaling terminate-instance-in-auto-scaling-group --region ap-northeast-2 \
     --instance-id <relay instance id> --no-should-decrement-desired-capacity
   ```
   수 분 뒤 `/healthz` 200과 `journalctl -u cloud-final`에 새 인증서 발급이 없는지 확인한다. `portal_web_image` 오류처럼 교체로 고쳐지지 않는 원인이면 교체가 반복되므로 이전 digest로 되돌린다.
10. `relay_count=2`는 AZ c에 두 번째 Auto Scaling group, EIP, `portal-origin-c.jammy.cloud`를 만들고 CloudFront origin group으로 대기시킨다. 사용 전 한 대를 종료해 failover를 확인한다. 1대 구성에서 AMI, instance type, user-data 변경 apply는 instance를 교체해 수 분 끊긴다. 2대 구성은 apply가 instance를 교체하지 않는다. 로그인 cookie 서명 key `PORTAL_SESSION_KEY`(base64 32 byte)가 없으면 relay process마다 무작위 key를 쓰므로 relay가 바뀌면 다시 로그인해야 한다. 2대로 늘리기 전에 두 relay에 같은 key를 secret으로 공급하는 변경이 필요하다. §6.9의 명령으로 한 대를 종료하고 `/healthz` 200을 확인한 뒤 다음 대를 종료한다.
11. 부하 시험: 시험 key를 쓰는 별도 조건에서 SSE 1,000 연결 30분과 교체 1회를 확인하고 polling 1,000 연결을 짧게 확인한다. 화면이 polling으로 오래 남으면 CloudFront 요청 비용이 월 약 $200까지 늘 수 있으므로 CloudFront 요청 수를 확인한다.
12. rollback: `portal_web_enabled=false`를 적용한다. 거점 동작은 영향이 없다. plan에 삭제가 있으므로 `terraform-plan` CI의 삭제 감지가 실패하는 것이 정상이다. `portal_foundation_enabled`와 `portal_plants_enabled`는 끄지 않는다. 끄면 secret이 30일 삭제 예약되어 다시 켤 때 apply가 실패한다. 이미 껐다면 flag를 `true`로 되돌리고 apply 전에 복구와 import를 한다.
   ```sh
   aws secretsmanager restore-secret --secret-id jammy/portal-users
   terraform -chdir=infra/aws import 'aws_secretsmanager_secret.portal_web["portal-users"]' \
     "$(aws secretsmanager describe-secret --secret-id jammy/portal-users --query ARN --output text)"
   aws secretsmanager restore-secret --secret-id jammy/portal-plants
   terraform -chdir=infra/aws import 'aws_secretsmanager_secret.portal_web["portal-plants"]' \
     "$(aws secretsmanager describe-secret --secret-id jammy/portal-plants --query ARN --output text)"
   ```

## 7. 외부 상태 게시

1. 게시자가 AWS에 올리는 전체 tenant 집합을 `portal_tenant_ids`에 반영한다. 한 tenant라도 `latest.json`이 없으면 전체 `data.state`가 `checking`이므로 새 tenant는 첫 게시를 확인한 뒤 추가한다. lease는 DB writer만, heartbeat는 observability hub의 Watchdog만 나타낸다.
2. apply 전 `aws lambda get-account-settings --query AccountLimit`로 동시 실행 한도를 확인한다(`reserved_concurrent_executions = 1`). `public_status_enabled=true`를 적용한다. relay에 `PORTAL_PUBLIC_STATUS_KEY`가 추가된다. `relay_count=1`이면 instance가 자동 교체된다. `relay_count=2`이면 자동 교체되지 않으므로 §6.10처럼 한 대씩 종료한다. `portal_plants_enabled`를 바꿀 때도 같다.
3. `public/status.json`의 `service.state`, `data.state`, `data.as_of`, `last_checked_at`을 확인한다. 180초를 넘은 데이터는 stale이고 Lambda가 멈추면 portal은 3분 뒤 확인 중으로 표시한다. 거점 portal에 표시할 공개 URL은 제공하지 않는다.
4. rollback은 `public_status_enabled=false`를 적용한다.

## 8. 거점 정지 알람

1. §6.3의 live 게시가 5초 간격으로 동작하는 것을 먼저 확인한다. 게시가 꺼진 상태에서 켜면 오경보가 난다.
2. `jammy-alerts` SNS 이메일 구독 확인을 수락한 상태인지 확인하고 `site_stop_alarm_enabled=true`를 적용한다. 1분마다 `portal/_live/now.json.gz`의 `LastModified`를 보고 60초를 넘거나 객체가 없으면 `jammy-site-stop`이 ALARM이 된다. 복구되면 OK 알림이 온다. 감지까지 약 2~3분이다.
3. 거점 게시를 의도적으로 멈추는 작업 전에는 flag를 끄거나 `aws cloudwatch disable-alarm-actions --alarm-names jammy-site-stop`을 쓰고 작업 뒤 `enable-alarm-actions`로 되돌린다.
4. 확인은 게시자를 잠시 멈춰 ALARM과 복구 OK를 받는 것으로 한다(거점 담당자 승인 필요).

