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

### 홍석현 수동 입력

| 입력 | 위치 |
|---|---|
| `site_public_cidrs`, `alert_email`, `slack_team_id`, `slack_channel_id` | `infra/aws/terraform.tfvars` |
| 기능 flag, `portal_tenant_ids`, `portal_web_image` | `infra/aws/terraform.tfvars` |
| `jammy/portal-users`, 선택 `jammy/portal-plants` 값 | `aws secretsmanager put-secret-value` |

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
