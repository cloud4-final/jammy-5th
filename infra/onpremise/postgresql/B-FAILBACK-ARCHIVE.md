# B에서 A로 복귀할 때 마지막 계량 구간 마감

## 확인된 상태

[A 복귀 스크립트](scripts/a-failback.sh)는 B 수신 Pod 종료와 `raw-b`의 processor 대기 해소를 확인한 뒤 lease를 A로 전환하고 B 보관기를 내린다. 마지막 시간분의 AWS 봉인은 별도 확인이 필요하다.

12/19 합동 시험 후 B 보관기 미ACK 704건을 모두 처리했다. 12/19 12시 KST의 순번 502–704, 812행은 AWS Parquet·manifest와 일치했고 `_SEALED`는 없었다. 마지막 B 계량 시각 12:16:51은 일반 봉인 기준인 13:10 초과보다 이르다. [시험 근거](https://teamjammyjammy.atlassian.net/browse/MWGL-32?focusedCommentId=10407)

## 다음 시험 체크리스트

1. **수신 종료 증거를 고정한다.** 복귀 회차·lease epoch, B 수신 Pod가 모두 사라진 시각과 `raw-b` 마지막 순번을 남긴다. 재조회에서 순번이 바뀌거나 B 수신이 다시 열리면 기존 증거를 다시 확인한다.
2. **B 사본을 원본과 대조한다.** 해당 producer와 시간의 순번·행 수·이벤트 ID 및 S3 Parquet·manifest 해시를 비교한다. 보관 consumer의 대기·미ACK 0과 ACK floor는 보조 근거로 사용한다. 누락·충돌 또는 확인되지 않은 순번이 있으면 해당 시간은 마감 대기로 남긴다. [JetStream consumer 상태](https://docs.nats.io/learn/monitoring/jetstream-health)
3. **명시적인 수신 종료 마감을 제안한다.** 실제 이벤트 watermark를 보존하고, 회차·거점·시간·최종 순번·검증된 파일을 묶은 종료 근거를 별도로 검증한다. 승인된 구현에서는 이 근거와 함께 `_SEALED`를 마지막에 `If-None-Match: *`로 게시한다. 이미 있으면 같은 본문인지 확인하고, 다른 본문이면 조사를 위해 멈춘다. [이벤트 시간과 유휴 입력](https://nightlies.apache.org/flink/flink-docs-stable/docs/dev/datastream/event-time/generating_watermarks/#dealing-with-idle-sources) · [S3 조건부 쓰기](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html)
4. **B1에서 확정 입력을 확인한다.** 같은 시간에 A·B가 교대했다면 예상 봉인 키를 모두 명시하고 각 사본과 중복을 대조한다. 12/19 12시 사례의 합격 기준은 B 812행 일치, 봉인 재실행 추가 0개, 동일 정산 재실행 추가 0행이다. [B1 서버 및 격리 검증](https://teamjammyjammy.atlassian.net/browse/MWGL-32?focusedCommentId=10408)

## 운영 반영 조건

현재 B1은 시간 종료보다 이른 watermark의 일반 봉인을 거절한다. 종료 근거를 읽는 방식과 B1의 B 경로 읽기 권한이 검증될 때까지 이 시간의 확정 정산은 대기한다. A 복귀와 서비스 재개에 AWS 마감 완료 대기 조건을 새로 추가하는 것은 별도 결정이다.
