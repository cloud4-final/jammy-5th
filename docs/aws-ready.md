# AWS 운영 인수 runbook

홍석현이 인증서 갱신부터 AWS 기능 활성화까지 순서대로 실행한다. CA 보유자, 거점 운영자와 AWS 작업 일정을 먼저 맞춘다.

## 0. PR merge 순서

jammy-5th PR을 #219, #220, #221, #222, #223, #224, #225, #226 순서로 하나씩 merge한다.

- merge 전에 해당 PR의 base가 `main`인지 확인한다. 앞 PR을 merge하면 head branch가 삭제되고 다음 PR의 base가 `main`으로 바뀐다. base가 `main`이 아니면 merge하지 않는다.
- **Create a merge commit**을 사용한다. squash merge는 다음 PR에 중복 commit과 충돌을 만든다.
- merge는 apply를 실행하지 않는다.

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

3. Kubernetes 담당자는 B context를 확인하고 `jammy` namespace의 기존 `jammy-replayer-b-cert` Secret에서 `tls.crt`와 `tls.key`를 함께 갱신한다. 원본이 GitOps 관리 대상이면 승인된 원본에도 반영한다. 다음 정상 Job에서 AWS lease 읽기 성공을 확인한다. 기존 인증서가 유효하면 실패 시 보관된 기존 쌍으로 되돌린다.
4. 같은 CA의 다른 인증서도 만료일을 점검한다. 이후 발급 대상은 `CN=archiver-a`, `CN=portal-publisher-a`, `CN=portal-publisher-b`이며 각각 별도 개인키와 Secret을 쓴다.

## 2. AWS 작업 준비

- AWS 담당자는 `infra/aws`의 기존 S3 backend 접근과 서비스별 조회·생성 권한, 작업에 필요한 `iam:PassRole` 및 edge의 SSM Run Command 권한을 확인한다. SCP 제한과 서울 리전의 Lambda layer 접근을 함께 확인한다.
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
  terraform -chdir=infra/aws apply aws-ready.plan
  ```
- PR의 plan과 실제 작업 창의 plan에서 교체·삭제를 확인한다. 기능이 이미 활성화된 state라면 기본값으로 되돌아간 plan을 승인하지 않는다. `terraform apply`와 거점 반영은 각각 권한이 있는 운영자가 수행한다.

## 3. 비용 경보와 files 보존

1. 수신자에게 `jammy-alerts` SNS 이메일 구독 확인을 받고, AWS Budget 메일도 실제로 받는지 확인한다. 비용 경보를 열 때 `aws_cost_guard_enabled=true`를 적용한다. 기본 한도는 월 USD 70, bucket 다운로드 50 GiB/일이다. `BytesDownloaded`는 청구 egress와 별개이고, 유료 S3 request metric을 사용하며 지표가 누락되면 이 알람은 정상으로 처리된다. 하루 단위 집계의 평가 지연을 감안한다.
2. #218 담당자와 `portal-reports/settlement/` 및 원본의 복구 창을 확인한 뒤 `files_lifecycle_enabled=true`를 적용한다. `get-bucket-lifecycle-configuration`에서 기존 버전 포함 noncurrent 1일, 미완료 멀티파트 7일, delete marker 정리와 `jammy-meter/`의 128 KiB 이상 객체 30일 전환을 확인한다. 전환량은 실제 객체 크기 분포로 산정한다.
3. 롤백은 해당 flag를 끄고 승인된 plan을 적용한다. 이미 만료된 버전은 복구할 수 없으며, 이미 전환된 객체의 클래스는 자동 복구되지 않는다.

`monthly_budget_usd`는 portal만이 아니라 AWS 계정 전체 비용의 월 한도다. 현재 기반 비용에 아래 표의 예상 증가분과 여유를 더해 `terraform.tfvars`에 설정하고, 접속 규모가 바뀌면 다시 맞춘다. 표는 화면을 계속 열어 둔 동시 접속자 기준의 월 비용 **추정**이며 단가 미검증, 부하 미측정이다. 24×7은 상시, 8h는 하루 8시간 × 22일이다.

| 동시 접속 | 사업자 portal 24×7 | 사업자 portal 8h | 운영 dashboard 24×7 | 운영 dashboard 8h |
|---|---|---|---|---|
| 10 | - | - | 약 $2 | 약 $0 |
| 100 | - | - | 약 $210 | 약 $30 |
| 500 | 약 $220 | 약 $40 | 약 $1,600 | 약 $290 |
| 1,000 | 약 $470 | 약 $100 | 약 $3,400 | 약 $720 |
| 5,000 | 약 $2,700 | 약 $570 | 약 $17,400 | 약 $4,200 |

`-`는 산정하지 않은 칸이다. 접속자와 무관한 고정비는 Secrets Manager interface endpoint 약 $19, secret 4개 약 $1.6, private zone 약 $0.5, snapshot·status Lambda 약 $1이다.

## 4. A 원본 사본 준비

1. `terraform output`에서 `rolesanywhere_trust_anchor_arn`, `archiver_rolesanywhere_profile_arn`, `archiver_a_role_arn`을 거점 담당자에게 전달한다. IAM 리소스와 CA는 기존 것을 쓴다. `CN=archiver-a` 인증서를 §1 방식으로 발급하고 A에 `jammy-archiver-a-cert`를 준비한다.
2. 활성화 전에 격리 JetStream에서 secondary 한도 4 KiB와 잘못된 AWS credential로 테스트한다. 포화 전 primary ACK, 포화 뒤 ACK 정지, credential 복구 후 drain과 ACK 재개를 확인한다. stream을 생성할 수 없어 기동이 막히는 경우도 시험한다.
3. 운영 JetStream에서 stream별 replica·예약량을 확인한다. 3 replica의 256 MiB 예약과 backlog age/count 경보를 준비하고 승인된 창에서 A SOPS values를 적용한다. `jammy-hybrid-files-2026`의 `jammy-meter/jammy-a/`를 지정한다. `jammy_archiver_secondary_uploads{result="ok"}`, `jammy_archiver_secondary_backlog_messages`와 객체 SHA-256 metadata를 manifest와 대조한다.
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

## 6. 사업자 포털 foundation, 게시, UI

1. 운영 tenant ID를 `portal_tenant_ids`에 기록하고 `portal_foundation_enabled=true`를 적용한다. `portal/<tenant>/1m/`만 7일 뒤 만료되고 `latest.json`은 유지된다. `portal_publisher_role_arns`, `portal_publisher_profile_arn`과 trust anchor ARN을 거점 담당자에게 전달한다.
   ```hcl
   portal_tenant_ids         = ["<tenant_id>"]
   portal_foundation_enabled = true
   ```
2. CA 보유자는 §1과 같은 방식으로 A/B 게시자 인증서를 발급한다. 클러스터 담당자는 실제 A/B Secret과 SOPS values에 ARN, 시스템 CA를 쓰는 Roles Anywhere profile 및 새 image digest를 반영한다. A Garage와 AWS의 게시 성공·실패를 각각 확인하고, B AWS 단독 모드는 평시 replicas 0을 유지한다. lease holder 교대와 CAS 재시도, epoch 및 `as_of` 후퇴 방지, AWS 두 가지 key의 결과를 확인한다.
3. AWS 담당자는 `jammy/portal-users`에 운영 계정과 tenant 매핑 JSON을 입력한다. 설비 매핑을 쓸 때만 `portal_plants_enabled=true`로 비밀 이름을 만든 후 `jammy/portal-plants`에 앱의 기존 JSON 형식을 넣는다. 값은 워크스테이션에서 `aws secretsmanager put-secret-value --secret-id jammy/portal-users --secret-string file://portal-users.json`처럼 파일을 전달한다. 노출 없이 버전 stage만 확인한다. 앱으로 로그인·tenant 분리를 검증하고, rotation 실패 시 Secrets Manager의 직전 버전으로 `AWSCURRENT`를 되돌린다.
   `portal-users.json` 형식이다. username에는 `:`를 쓸 수 없고 `tenant`는 `portal_tenant_ids`의 값이다.

   ```json
   {"<user>":{"password":"<pw>","tenant":"<tenant_id>"}}
   ```

   `portal-plants.json` 형식이다. 좌표는 위도 33.0~38.7, 경도 125.6~129.8 안이어야 한다.

   ```json
   {"<asset_id>":{"name":"<name>","lat":<lat>,"lon":<lon>}}
   ```

   ```sh
   aws secretsmanager put-secret-value --secret-id jammy/portal-users --secret-string file://portal-users.json
   aws secretsmanager put-secret-value --secret-id jammy/portal-plants --secret-string file://portal-plants.json
   ```
4. app release의 commit SHA와 GHCR의 `linux/arm64` 하위 manifest digest를 기록한다. `docker buildx imagetools inspect --raw <image:release-tag>`의 `.manifests[]`에서 OS와 architecture를 확인한다. 로컬 추출과 CI manifest에 같은 하위 digest를 넣는다. 패키지 접근이 필요하면 승인된 사용자로 Docker에 로그인한다. `infra/aws/scripts/fetch_lambda.sh portal-web sha256:<digest>`를 실행해 `/portal-web`을 추출하고 `infra/aws/build/portal-web/SHA256SUMS`를 확인한다. ZIP 루트에는 실행 가능한 `run.sh`와 `app`이 들어간다. adapter는 서울 arm64 layer v30을 사용한다.
   선행 PR은 게시와 portal reader의 [jammy-application #138](https://github.com/cloud4-final/jammy-application/pull/138), chart와 site values의 [jammy-k8s #143](https://github.com/cloud4-final/jammy-k8s/pull/143)이다. §5의 B 게시자도 같은 두 PR이 필요하다.

   `infra/aws/build/`는 gitignore 대상이다. `portal_web_enabled` 또는 `operator_ui_enabled`를 켠 뒤에는 새 clone이나 다른 PC의 모든 `plan`/`apply` 전에 기록한 digest로 `fetch_lambda.sh`를 다시 실행한다.

   `portal_web_reserved_concurrency`의 기본값 `-1`은 예약하지 않는다. 권장값은 `100`이다. 예약값은 이 Lambda의 동시 실행 상한이기도 하며 초과 요청은 429다. 설정 전 `aws lambda get-account-settings --query AccountLimit`를 확인한다. `UnreservedConcurrentExecutions`에서 새로 예약할 합계를 뺀 값이 100 이상이어야 하며 부족하면 Service Quotas에서 상향한다.
5. foundation, 비밀 입력 및 AWS 게시가 확인되면 `portal_web_enabled=true`를 적용한다. CloudFront 기본 주소, 직접 접근 가능한 NONE Function URL의 앱 인증, `/healthz`, tenant 격리, history와 report 최신 파일을 검증한다. 실제 IAM에서 없는 객체의 403/404도 확인한다. custom DNS는 별도 작업에서 Route53 NS 세트와 위임, us-east-1 ACM CNAME과 발급을 확인한 다음 `portal_custom_domain=true`로 연다.
6. 공유 state의 CI에 비밀 없는 JSON repository variable `AWS_READY_PLAN_TFVARS`와 대상별 SHA/digest를 담은 `AWS_READY_LAMBDA_IMAGES`(예제 `{"portal-web":{"commit":"<sha>","digest":"sha256:<digest>"}}`)를 같은 값으로 설정한다. CI 토큰에 GHCR package Read access를 부여한다. clean CI의 기본 off plan 및 운영 입력의 active plan을 각각 확인한다. 제거·교체 대상이 있는 plan은 작업자가 검토한다.
7. UI 롤백은 기존 거점 포털로 되돌리고 승인된 작업 창에서 custom DNS 또는 `portal_web_enabled`를 끈다. publisher 롤백은 SOPS에서 AWS 게시를 끄며 기존 A Garage 게시를 확인한다. 저장된 객체의 보존이 필요하면 foundation을 유지한다.
8. flag를 끄는 rollback은 리소스를 삭제하므로 apply가 끝나기 전까지 `terraform-plan` CI가 삭제 감지로 실패한다. 의도한 동작이며 plan의 삭제 대상을 확인한 뒤 apply한다.
9. `portal_foundation_enabled`와 `portal_plants_enabled`는 secret 이름을 관리한다. 끄면 secret이 30일 삭제 예약되고 그 기간에 다시 켜면 apply가 실패하므로 끄지 않는다. 이미 껐다면 flag를 `true`로 되돌리고 apply 전에 복구와 import를 한다. `portal-plants`도 같은 방식이다.

   ```sh
   aws secretsmanager restore-secret --secret-id jammy/portal-users
   terraform -chdir=infra/aws import 'aws_secretsmanager_secret.portal_web["portal-users"]' \
     "$(aws secretsmanager describe-secret --secret-id jammy/portal-users --query ARN --output text)"
   ```

## 7. 운영 dashboard 읽기, 공개, 쓰기

1. [jammy-application #137](https://github.com/cloud4-final/jammy-application/pull/137)(validator)과 [#141](https://github.com/cloud4-final/jammy-application/pull/141)(proxy)을 포함한 release를 준비한다. #141은 base가 `aws-ready/dashboard-base`이므로 #137과 [#138](https://github.com/cloud4-final/jammy-application/pull/138) merge 뒤 `main`으로 rebase하고 base를 바꿔 merge한다. B NodePort 예시는 [jammy-k8s #143](https://github.com/cloud4-final/jammy-k8s/pull/143)에 있다. 거점 담당자는 A/B Read API와 `X-Jammy-As-Of`를 활성화하고 B의 실제 HelmRelease SOPS values에서 NodePort 30081을 연다. 차트 예시만 바꾼 상태로는 B가 계속 ClusterIP다. 두 edge에서 세 A 노드와 B 노드의 WG 주소로 30081을 확인한다.
2. `operator_ui_secrets_enabled=true`로 이름을 만든다. `jammy/dashboard-users`는 거점과 동일한 사용자-비밀번호 JSON map을 넣고, `jammy/dashboard-hmac`은 양 거점 instruction API가 dashboard에 사용하는 동일 키를 SecretString으로 넣는다. snapshot은 사용자 map의 첫 계정을 사용한다. 운영 인증 값은 Secrets Manager의 이전 버전으로 롤백할 수 있다.
   `dashboard-users.json`은 `{"<user>":"<pw>"}` 형식이다. `dashboard-hmac`은 JSON이 아닌 평문 키다. Lambda는 SecretString을 그대로 키로 쓰므로 끝에 줄바꿈을 넣지 않는다.

   ```sh
   printf '%s' '<거점 dashboard HMAC 키>' > dashboard-hmac.txt
   aws secretsmanager put-secret-value --secret-id jammy/dashboard-users --secret-string file://dashboard-users.json
   aws secretsmanager put-secret-value --secret-id jammy/dashboard-hmac --secret-string file://dashboard-hmac.txt
   ```
3. §6의 방식으로 release commit와 `linux/arm64` manifest digest를 기록하고 `infra/aws/scripts/fetch_lambda.sh operator-dashboard sha256:<digest>`를 실행한다. 두 앱 digest와 운영 flags를 공유 state plan 입력에 함께 기록한다. `operator_ui_enabled=true`를 적용하되 공개와 쓰기 flag는 off로 둔다. S3 route table, Secrets Manager endpoint, edge private DNS 및 SG를 확인한다.
   snapshot Lambda는 `reserved_concurrent_executions = 1`을 쓴다. apply 전 `aws lambda get-account-settings --query AccountLimit`로 동시 실행 한도를 확인한다. `operator_ui_reserved_concurrency`의 기본값 `-1`은 예약하지 않으며 권장값은 `50`이다. 초과 요청은 429다. 비예약 동시 실행 100을 남겨야 하므로 `UnreservedConcurrentExecutions`는 아직 예약하지 않은 값의 합계(snapshot 1, public status 1, 권장값 사용 시 portal 100·운영 50) + 100 이상이어야 한다. 처음부터 모두 켜면 252 이상이다. 부족하면 Service Quotas에서 상향한다.
4. 두 edge에서 SSM Run Command로 `sudo /usr/local/bin/haproxy-apply`를 순차 실행한다. 각 edge의 SSM 적용 버전, 설정 검사와 reload 성공을 기록하고 다음 edge로 넘어간다. edge user_data나 EC2 교체는 필요 없다. AWS snapshot Lambda의 1분 갱신과 기본 API 4종, `basis_as_of`, 별도 `generated_at`, S3 gateway 접근을 확인한다. 한 edge에서 연결 오류·timeout·5xx가 발생해도 읽기가 이어지는지, 양쪽이 실패할 때 snapshot만 반환되고 상세·다른 query는 503인지 확인한다.
   ```sh
   for edge in jammy-edge-a jammy-edge-c; do
     id=$(aws ec2 describe-instances --filters "Name=tag:Name,Values=$edge" "Name=instance-state-name,Values=running" \
       --query 'Reservations[0].Instances[0].InstanceId' --output text)
     cmd=$(aws ssm send-command --instance-ids "$id" --document-name AWS-RunShellScript \
       --parameters 'commands=["sudo /usr/local/bin/haproxy-apply"]' --query Command.CommandId --output text)
     aws ssm wait command-executed --command-id "$cmd" --instance-id "$id"
     result=$?
     aws ssm get-command-invocation --command-id "$cmd" --instance-id "$id" \
       --query '[Status,StandardOutputContent,StandardErrorContent]'
     [ "$result" -eq 0 ] || break
   done
   aws ssm get-parameter --name /jammy/edge/haproxy-cfg --query Parameter.Version
   ```
5. 인증·읽기 결과 확인 뒤 `operator_ui_public_enabled=true`를 적용한다. CloudFront 기본 HTTPS 주소와 NONE Function URL에서 앱 인증이 필요한지 확인한다. CloudFront의 `Authorization`, `Origin`, query 전달과 cache disabled를 확인한다. 운영자 UI 공개는 Basic Auth 승인 뒤 진행한다. custom DNS는 승인된 경우에만 §6과 같은 절차로 `operator_custom_domain=true`를 적용한다.
6. 기본 CloudFront 주소를 쓰면 출력 `operator_ui_url`을 `operator_ui_viewer_origin`으로 설정한다. 운영 쓰기 승인 뒤 `operator_ui_writes_enabled=true`를 반영하고 양 edge에서 다시 순차 reload한다. `POST /v1/instructions`가 기존 router에 도달하고 정상 전달 200, 큐 보관 202, 근거가 유효하지 않은 요청 422가 UI에 구분되는지 확인한다. POST 응답 불명 또는 재시도는 원래 지시 ID를 유지한다. 시험 지시 실제 제출은 별도 승인으로 수행한다. CloudWatch에서 Lambda Errors/Duration, 읽기 fallback, snapshot age, 제출 결과 로그를 확인한다.
7. 쓰기 롤백은 `operator_ui_writes_enabled=false`를 적용하고 양 edge에서 설정을 reload한다. edge 변경 롤백에는 이전 SSM 설정 복구와 순차 reload가 필요하다. 공개 경로를 거두려면 `operator_ui_public_enabled=false`를 적용한다. 기존 거점 UI를 검증한 후 필요 시 AWS UI/S3 snapshot을 끈다.
8. `operator_ui_secrets_enabled`는 끄지 않는다. 끄면 secret이 30일 삭제 예약되고 그 기간에 다시 켜면 apply가 실패한다. 이미 껐다면 flag를 `true`로 되돌리고 apply 전에 복구와 import를 한다. `dashboard-hmac`도 같은 방식이다.

   ```sh
   aws secretsmanager restore-secret --secret-id jammy/dashboard-users
   terraform -chdir=infra/aws import 'aws_secretsmanager_secret.operator_ui["dashboard-users"]' \
     "$(aws secretsmanager describe-secret --secret-id jammy/dashboard-users --query ARN --output text)"
   ```

## 8. 외부 상태 게시

1. 게시자가 AWS에 올리는 전체 tenant 집합을 `portal_tenant_ids`에 반영한다. 목록 변경은 게시자 설정과 함께 검토한다. lease는 DB writer만, heartbeat는 observability hub의 Watchdog만 나타낸다.
2. `public_status_enabled=true`를 적용한다. `terraform output -raw public_status_url`로 발행된 주소를 조회한다. AWS portal Lambda에는 자동 연결되고 거점 portal은 선택적으로 `portalWeb.publicStatusURL`에 넣는다.
   이 Lambda도 `reserved_concurrent_executions = 1`을 쓴다. apply 전 §7.3의 동시 실행 한도 확인을 수행한다.
3. `curl --fail`로 `service.state`, `data.state`, `data.as_of`, `last_checked_at`을 검증한다. 대상 하나가 누락되면 checking이며 모두 있으면 가장 오래된 시각을 기준으로 180초를 초과한 데이터를 stale로 본다. OAC가 `public/status.json`만 읽을 수 있는지와 30초 TTL을 확인한다. Lambda가 멈추면 portal은 3분 뒤 확인 중으로 표시한다.
4. 롤백 시 거점의 상태 URL을 거둔 뒤 승인된 plan에서 `public_status_enabled=false`로 돌아간다. AWS portal과 거점 portal의 기본 화면이 응답하는지 확인한다.
