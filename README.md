# AE-Sentinel Backend

실시간 장력센서 역치 설정 API와 운영 소스 동기화 범위는 [TENSION_THRESHOLDS.md](TENSION_THRESHOLDS.md)를 참고한다.

음향 방출(AE) 기반 계류삭 파단 예측·관제의 **서버리스 백엔드**(AWS Application
Account). IoT에서 올라온 AE 이벤트를 검증하고, 최근 이벤트 **윈도**로 위험도를
추론하며, 위험 판정 시 스냅백 위험구역 계산·경보(SNS)·실시간 전파(WebSocket)까지
담당한다. REST API로 계류삭·선박·볼라드·이벤트·경보를 조회/관리한다.

- 구현: `application-api/` (Python Lambda) · 인프라: `infra/application-account/` (SAM)
- 계약 기준: [인터페이스 계약](https://github.com/AWS-PBL-6/docs/blob/main/docs/contracts/team-collaboration-interfaces.md) ·
  [contracts 스키마](https://github.com/AWS-PBL-6/docs/tree/main/packages/contracts)
- 컴포넌트 내부(핸들러·서비스·로컬 실행): [`application-api/README.md`](application-api/README.md)

---

## 실시간 파이프라인

```text
IoT Rule ─▶ ingest(handler) ─▶ validate(ae-feature-event.v2)
                                   │
                                   ├─ 윈도 조립: 직전 W개 이벤트 → 윈도 벡터
                                   │   └─ 이벤트 3개 미만 → "warming-up"(NORMAL, 모델 호출 없음)
                                   ├─ 추론: 로컬 윈도 XGBoost | SageMaker 엔드포인트
                                   ├─ 시간축 정책(히스테리시스: warn/danger 임계 + EMA + 연속 히트)
                                   ├─ 이벤트 저장 + 라인 최신 상태 갱신
                                   ├─ WS push (line.status.updated | risk.caution | risk.danger)
                                   ├─ CAUTION/DANGER: Agent 안내 + SNS 이메일/SMS + WS(alert.sent)
                                   └─ DANGER 전용: 스냅백 반경·폴리곤
```

모델은 개별 이벤트가 아니라 **한 계류삭의 최근 이벤트 스트림**을 분류한다. 백엔드가
`repo.list_events(lineId, limit=W-1)`로 직전 이벤트를 모아 윈도 벡터를 조립해
추론 요청에 싣는다. 상세 근거는
[진행 보고서 §6](https://github.com/AWS-PBL-6/docs/blob/main/docs/reports/progress-report-2026-07-09.md).

## Lambda 진입점

| 핸들러 | 트리거 | 역할 |
|---|---|---|
| `handlers.ingest.handler` | IoT Rule (동일 계정) | 이벤트 검증·중복 제거 → 윈도 추론 오케스트레이션 |
| `handlers.rest_api.handler` | API Gateway (REST proxy) | 아래 `/v1` 라우트 전체 + 문서 |
| `handlers.websocket.handler` | API Gateway WebSocket | `$connect`/`$disconnect` 연결 관리 |
| `handlers.port_mooring_sync.handler` | EventBridge Schedule (10분) | Port-MIS 재항 화물선 자동 계류·출항 반영(`services/port_mooring_sync.py`) |

---

# REST API (`/v1`)

## 공통 규약

- **인증**: API Gateway JWT authorizer — `Authorization: Bearer <Cognito IdToken>`.
- **응답 envelope** (성공/실패 공통):
  ```json
  { "requestId": "req-…", "timestamp": "2026-07-09T07:00:00.000Z",
    "data": { }, "error": { "code": "…", "message": "…" } }
  ```
  성공은 `error: null`, 실패는 `data: null`. 생성은 `201`, 그 외 성공은 `200`.
- **시간**: UTC ISO 8601 밀리초 + `Z` (예: `2026-07-09T07:00:00.000Z`).
- **문서**: `GET /docs` (Swagger UI), `GET /openapi.yaml` (OpenAPI 스펙, 공개).

### 에러 코드

| 코드 | HTTP | 의미 |
|---|---|---|
| `VALIDATION_ERROR` | 400 | 필드 누락·타입·범위 위반 |
| `DUPLICATE_EVENT` | 409 | 동일 `eventId` 재수신(at-least-once 정상 동작) |
| `ALREADY_EXISTS` | 409 | 동일 id 리소스 존재 |
| `LINE_NOT_FOUND` · `EVENT_NOT_FOUND` · `ALERT_NOT_FOUND` · `VESSEL_NOT_FOUND` · `BOLLARD_NOT_FOUND` | 404 | 리소스 없음 |
| `BOLLARD_FULL` | 409 | 볼라드당 라인 정원(2) 초과 |
| `BOLLARD_IN_USE` | 409 | 라인이 남은 볼라드 삭제 시도 |
| `SENSOR_ALREADY_BOUND` | 409 | 이미 실센서가 연동된 계류삭 재연동(VIRTUAL→DEVICE만 허용) |
| `SENSOR_IN_USE` | 409 | 다른 계류삭이 사용 중인 센서 배정 시도 |
| `LINE_SENSOR_NOT_BOUND` | 409 | 센서 미연동(PENDING) 계류삭의 이벤트 수신 |
| `SENSOR_LINE_MISMATCH` | 409 | 이벤트 `deviceId`와 계류삭 배정 센서 불일치 |
| `LINE_MOORED` | 409 | 계선 중 라인의 볼라드 변경/해제 시도 |
| `ROUTE_NOT_FOUND` | 404 | 매칭 라우트 없음 |
| `INTERNAL_ERROR` | 500 | 미처리 예외 |

## 계류삭 (Lines)

| Method | Path | 설명 |
|---|---|---|
| `GET` | `/v1/lines` | 전체 계류삭 최신 상태 |
| `GET` | `/v1/lines/{lineId}` | 단건 상세 |
| `POST` | `/v1/lines` | 생성 (`lineId` 생략 시 `mooring-<날짜>-<hex>` 자동) |
| `PUT` | `/v1/lines/{lineId}` | 부분 수정 |
| `DELETE` | `/v1/lines/{lineId}` | 삭제 |
| `POST` | `/v1/lines/{lineId}/sensor` | 계류삭 연결 고리에 센서 연동 (`DEVICE\|VIRTUAL`) |

**LineStatus** (응답): `lineId, siteId, berthId, riskLevel(NORMAL|CAUTION|DANGER),
riskScore(0..1), updatedAt, layout, sensorMode, sensorId?, sensorBoundAt?,
bollardId?, vesselId?, lastEventId?, snapbackZone?, deviceOnline, lastSeenAt?`
**생성/수정 body**: `siteId, berthId`(필수) · `lineId?, riskLevel?, riskScore?,
bollardId?, vesselId?, deviceOnline?, sensorMode?, sensorId?` 등.
규칙: 센서는 한 계류삭에만 전용 배정(`SENSOR_IN_USE`), 볼라드당 최대 2라인
(`BOLLARD_FULL`), 미계선 라인은 항상 `NORMAL`, 계선 중 볼라드 변경 금지(`LINE_MOORED`).

## 이벤트 (Events)

| Method | Path | 설명 |
|---|---|---|
| `GET` | `/v1/events` | 이력 조회 · query `lineId`, `riskLevel`, `limit`(1–200, 기본 50) |
| `GET` | `/v1/events/{eventId}` | 단건 상세 |
| `POST` | `/v1/events` | 수동 생성 (`lineId`, `riskLevel` 필수) |
| `PUT` | `/v1/events/{eventId}` | 수정 |
| `DELETE` | `/v1/events/{eventId}` | 삭제 |
| `POST` | `/v1/events/{eventId}/ack` | 경보 확인(Acknowledge) 처리 |
| `POST` | `/v1/events/{eventId}/workflow` | 처리 상태 변경 (`workflowStatus`, `workflowNote?`, `handledBy?`) |

**EventRecord** (응답 주요): `eventId, traceId, lineId, riskLevel, riskScore,
classProbabilities{NORMAL,CAUTION,DANGER}, modelVersion, occurredAt, createdAt,
features, context, snapbackZone?, alertMessage?, acknowledged, acknowledgedAt?,
workflowStatus(NEW|ACKNOWLEDGED|IN_PROGRESS|RESOLVED|FALSE_POSITIVE),
workflowUpdatedAt?, workflowNote?, handledBy?`
`acknowledged=true` 는 **운영자가 경보를 확인했다**는 뜻이며, 처리 완료/오탐 종결은
`workflowStatus` 로 별도 관리한다. 대시보드의 활성 위험 이벤트 수는
`RESOLVED`/`FALSE_POSITIVE` 를 제외한다.

## 경보 (Alerts)

| Method | Path | 설명 |
|---|---|---|
| `GET` | `/v1/alerts` | 경보 이력 (query `limit`) |
| `GET` | `/v1/alerts/{alertId}` | 단건 상세 |
| `DELETE` | `/v1/alerts/{alertId}` | 삭제 |
| `POST` | `/v1/alerts/test` | 테스트 경보 발송 (body `{"lineId"?}`) — SNS·WS 경로 점검용 |

## SMS 수신자 (SMS Recipients)

`CAUTION/DANGER` 이벤트 발생 시 기존 SNS topic 이메일 발행을 수행하고, 활성화되고 SMS 수신 동의된
수신자에게 직접 SMS fan-out 을 수행한다. `siteId`/`berthId` 가 비어 있으면 전체
대상으로 간주하고, 값이 있으면 이벤트의 site/berth 와 일치할 때만 발송한다.

| Method | Path | 설명 |
|---|---|---|
| `GET` | `/v1/sms-recipients` | SMS 수신자 목록 |
| `GET` | `/v1/sms-recipients/{recipientId}` | 단건 |
| `POST` | `/v1/sms-recipients` | 생성 (`name`, `phoneNumber` 필수, E.164 형식) |
| `PUT` | `/v1/sms-recipients/{recipientId}` | 수정 |
| `DELETE` | `/v1/sms-recipients/{recipientId}` | 삭제 |

**SmsRecipientRecord**: `recipientId, name, phoneNumber, siteId?, berthId?, role?,
enabled, smsOptIn, notes?, lastNotifiedAt?, createdAt, updatedAt`

## 선박 (Vessels) + 접안/출항 워크플로

| Method | Path | 설명 |
|---|---|---|
| `GET` | `/v1/vessels` | 전체 선박 |
| `GET` | `/v1/vessels/{vesselId}` | 단건 |
| `POST` | `/v1/vessels` | 생성 (`name` 필수) |
| `PUT` | `/v1/vessels/{vesselId}` | 수정 |
| `DELETE` | `/v1/vessels/{vesselId}` | 삭제 |
| `POST` | `/v1/vessels/{vesselId}/berthing` | **접안** — 선석의 미배정 라인 자동 귀속(또는 body `bollardIds` 지정) + 상태 `BERTHED` |
| `POST` | `/v1/vessels/{vesselId}/departure` | **출항** — 라인 매핑 해제 + 상태 `DEPARTED` |

**VesselRecord**: `vesselId, name, siteId, berthId, status(BERTHED|APPROACHING|
DEPARTED), imo?, vesselType?, lengthOverallM?, lat?, lon?, createdAt, updatedAt`
접안/출항 응답: `{ vessel, attachedLineIds }` / `{ vessel, releasedLineIds }`.
접안은 원자적 — 점유 라인 충돌 시 `ALREADY_EXISTS`로 전부 롤백.

## 계류삭 센서 온보딩 + 볼라드

| Method | Path | 설명 |
|---|---|---|
| `GET` | `/v1/bollards` | 전체 볼라드(안벽 연결 지점 자산) |
| `GET` | `/v1/bollards/{bollardId}` | 단건 |
| `POST` | `/v1/bollards` | 생성 (`siteId, berthId` 필수) |
| `PUT` | `/v1/bollards/{bollardId}` | 수정 |
| `DELETE` | `/v1/bollards/{bollardId}` | 삭제(라인 남으면 `BOLLARD_IN_USE`) |
| `GET` | `/v1/sensors` | AWS IoT Core에 실제 등록된 피에조 압전센서 목록(배정 상태 포함) |

**BollardRecord**: `bollardId, siteId, berthId, positionM, label?, twinSlot?,
createdAt, updatedAt`. 볼라드는 센서를 소유하지 않는다.

센서 온보딩은 `POST /v1/lines/{lineId}/sensor`에서 수행한다. 규칙은
PENDING→DEVICE(`sensorId` 필수)|VIRTUAL, 이후 재연동 거부(`SENSOR_ALREADY_BOUND`),
유일 예외는 VIRTUAL→DEVICE다. 실센서 `sensorId`는 전체 계류삭에서 유일하다.
관리 화면은 `GET /v1/sensors` 결과에서 센서를 선택하므로 관리자가 장비 ID를
암기하거나 직접 입력하지 않는다.

## 대시보드

| Method | Path | 설명 |
|---|---|---|
| `GET` | `/v1/dashboard/summary` | 요약: `totalLines, riskCounts, activeDangerEvents, totalEvents, totalAlerts, totalVessels, totalBollards, recentEvents[], generatedAt` |

---

## 인입 계약 — IoT AE 이벤트 (ae-feature-event.v2)

엣지(계류삭 연결 고리 부착 피에조 센서)가 IoT로 발행하는 per-event 이벤트. 검증 후
윈도 조립에 사용된다. (스키마:
[`ae-feature-event.v2.json`](https://github.com/AWS-PBL-6/docs/blob/main/packages/contracts/schemas/iot/ae-feature-event.v2.json))

```json
{ "schemaVersion": "1.0.0", "eventType": "ae.feature.detected",
  "eventId": "evt-…", "traceId": "trc-…", "occurredAt": "…Z",
  "source": { "account": "iot", "service": "esp32-piezo", "deviceId": "piezo-mooring-103" },
  "payload": {
    "siteId": "busan", "berthId": "PNC-1", "lineId": "mooring-103",
    "features": { "amplitudeDbAe": 92.4, "freqLowKhz": 20, "freqHighKhz": 184.6,
                  "durationMs": 4.7, "hitCount": 31, "snrDb": 42.1,
                  "signalType": "High amplitude" },
    "context":  { "ambientNoiseDb": 36.2, "rainMmh": 0, "windMps": 4.3,
                  "craneActive": 0, "ropeMblKn": 700 } } }
```

- `signalType` ∈ `Low amplitude | Low to high frequency | Medium amplitude | High amplitude`.
- `context`의 `ropeMblKn`/`tensionEstimateKn`은 선택 — 스냅백 반경 산정에 사용.
- 추론 요청(`inference-request.v2`)의 `modelInput`은 개별 특징이 아니라 **윈도
  집계 17개 피처**(`amp_mean … crane`)이며, 응답은 `riskLevel, riskScore,
  classProbabilities, modelVersion`.

## 실시간 계약 — WebSocket (ws-risk-message.v1)

백엔드 → 프론트 push 메시지. `type` 종류:
`line.status.updated`, `risk.caution.detected`, `risk.danger.detected`,
`sensor.reading.received`, `snapback.zone.updated`, `alert.sent`, `device.offline`.
`data`: `{ lineId, riskLevel, riskScore, lastEventId?, occurredAt?, measurement?,
deviceOnline?, lastSeenAt?, snapbackZone?, alertMessage? }`. 피에조 추론 이벤트의
`measurement`에는 `sensorKind=PIEZO`, `eventId`, `sensorId`, `freqHz`, `loadRatio`가
실린다. 원시값은 `sensor.reading.received`로 SageMaker 추론 전에 즉시 전달되고,
판정 위험도는 추론 완료 후 `risk.*`로 별도 전달된다.
(스키마: [`ws-risk-message.v1.json`](https://github.com/AWS-PBL-6/docs/blob/main/packages/contracts/schemas/websocket/ws-risk-message.v1.json))

장력센서 2채널 프레임은 별도 타입 `tension.reading.received`로 전달된다. `data`는 `{ lineId, tension }`이며
`riskLevel`이 없다. AI 판정과 분리된 임계값 경고이고 단위는 ADC count다.
(스키마: [`ws-tension-message.v1.json`](https://github.com/AWS-PBL-6/docs/blob/main/packages/contracts/schemas/websocket/ws-tension-message.v1.json),
운영 절차: [장력센서 2채널 실시간 연동 가이드](https://github.com/AWS-PBL-6/docs/blob/main/docs/operations/tension-sensor-live-guide.md))

---

## 배포

**2단계 추론 전략** — 코드 변경 없이 환경변수로 전환:

1. **λ 내장 추론(PoC)**: `LOCAL_ML_MODEL_PATH`에 윈도 XGBoost 아티팩트(수 MB) 지정.
   Lambda 패키지에 동봉 가능.
2. **SageMaker 엔드포인트**: `SAGEMAKER_ENDPOINT` 설정 시 우선 사용.

추론 클라이언트 우선순위: `SAGEMAKER_ENDPOINT` → `LOCAL_ML_MODEL_PATH` → mock.

### 주요 환경변수

| 변수 | 용도 |
|---|---|
| `LINES_TABLE`, `EVENTS_TABLE`, `ALERTS_TABLE`, `VESSELS_TABLE`, `BOLLARDS_TABLE` | DynamoDB 테이블 (`LINES_TABLE`+`EVENTS_TABLE` 설정 시 DynamoDB, 아니면 in-memory) |
| `CONNECTIONS_TABLE`, `WEBSOCKET_ENDPOINT` | WS 연결 영속화 + push 콜백 |
| `SAGEMAKER_ENDPOINT` / `SAGEMAKER_ASSUME_ROLE_ARN` | 추론 엔드포인트(동일 계정 / 타 계정) |
| `LOCAL_ML_MODEL_PATH` | (로컬) 윈도 XGBoost 아티팩트 경로 |
| `SNS_TOPIC_ARN`, `BEDROCK_MODEL_ID` | 경보 발송 · 경보 문장 생성 |
| `AWS_REGION` | 기본 `ap-northeast-2` |

미설정 항목은 mock/로컬로 자동 대체 — 필요한 서비스만 점진 연결. SAM 템플릿은
`infra/application-account/template.yaml`.

## 로컬 실행 (AWS 불필요)

```bash
# 전체 파이프라인 자립 데모 (웜업→CAUTION→DANGER→스냅백→경보)
python3 application-api/scripts/local_demo.py

# 데이터셋 세션 리플레이 E2E (위험 세션 → DANGER 승격·알림 검증)
PYTHONPATH=<repo>/.vendor_ml \
  python3 application-api/scripts/replay_session.py \
  --src ~/Downloads/port_bollard_ae_dataset.csv
```

윈도 XGBoost 아티팩트를 쓰려면 `LOCAL_ML_MODEL_PATH`를
`ml/training-pipeline/artifacts/port-latest/model_artifact.json`로 지정한다.
