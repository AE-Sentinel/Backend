# application-api

AE-Sentinel의 **Application(백엔드) 도메인** 서버리스 백엔드다. IoT · 백엔드 · ML은
단일 팀 AWS 계정을 공유하며, 이 컴포넌트는 그 계정 안의 Application 도메인에 속한다.
IoT에서 올라온 AE feature event를 검증하고, ML 추론을 오케스트레이션하며, 위험
판정 시 스냅백 위험구역 계산 · 알림 · 실시간 전파까지 담당한다.

계약 기준 문서는 `docs/docs/contracts/team-collaboration-interfaces.md` 와
`docs/packages/contracts/` 이다.

## 실시간 파이프라인

```text
IoT ─▶ ingest ─▶ validate(v2) ─▶ 윈도 조립(직전 W개) ─▶ 추론(로컬 XGBoost | SageMaker)
                                    │                     └─ 3개 미만 → warming-up(NORMAL)
                                    └─ 시간축 정책 ─┬─ NORMAL/CAUTION ─▶ 상태 저장 + WS push
                                                    ├─ CAUTION/DANGER ─▶ Agent ─▶ SNS 이메일/SMS + WS
                                                    └─ DANGER ─▶ snapback(물리)
```

- 검증 성공 이벤트만 내부로 전달하고, `eventId` 기준으로 idempotency를 보장한다.
- 모델은 개별 이벤트가 아니라 **최근 W개 이벤트 윈도**를 분류한다(warming-up 단락 포함).
- `DANGER`일 때만 물리 엔진이 반경·폴리곤을 계산한다. Agent 안내와 알림은 `CAUTION/DANGER`에 발송한다.
- Bedrock은 좌표를 계산하지 않고 경보 문장만 생성한다(미설정 시 템플릿 문장).

## 디렉토리

```text
src/
  common/        # config, ids/time, errors, REST proxy 헬퍼
  models/        # 계약 타입(contracts) + 저장 레코드(records)
  clients/       # SageMaker · SNS · Bedrock · WebSocket (로컬 mock fallback 포함)
  repositories/  # 저장소 (기본 in-memory, 환경변수 설정 시 DynamoDB)
  services/      # validation · inference · snapback · alert · query
  handlers/      # Lambda 진입점 (ingest · rest_api · websocket)
scripts/
  local_demo.py  # AWS 없이 전체 파이프라인 로컬 시연
tests/
```

## Lambda 진입점 (핸들러)

| 핸들러 | 트리거 | 역할 |
| --- | --- | --- |
| `handlers.ingest.handler` | IoT Rule (동일 계정 invoke) | 이벤트 검증 · 중복 제거 후 오케스트레이션 실행 |
| `handlers.tension.handler` | IoT Rule `aesentinel/+/tension` | 장력센서 2채널 프레임 검증, 조건부 저장, WebSocket 전송(추론, 알림 없음) |
| `handlers.rest_api.handler` | API Gateway (REST proxy) | 아래 `/v1` 라우트 전체 |
| `handlers.websocket.handler` | API Gateway WebSocket | `$connect` / `$disconnect` 연결 관리 |

> PoC 단순화를 위해 REST는 단일 라우터 Lambda로 통합했고, 오케스트레이터는 ingest
> 안에서 in-process로 호출한다. 문서상의 Lambda 분리(app-run-inference 등)는
> `services/` 로직을 그대로 재사용해 이후 분리할 수 있다.

## REST API (`/v1`)

전체 엔드포인트(lines+센서 온보딩 · events · alerts · vessels+접안/출항 · bollards ·
dashboard)와 요청/응답 스키마·에러 코드는 **[레포 루트 README](../README.md)** 의
REST API 레퍼런스를 참조한다. 스웨거 UI는 배포 후 `GET /docs`.
응답은 계약의 표준 envelope를 따른다: `{ requestId, timestamp, data, error }`.

## 로컬 실행 (AWS 불필요)

환경변수가 없으면 저장소는 in-memory, AWS 클라이언트는 mock으로 동작한다.
데모 라인(mooring-01~03)이 미리 시드되어 있다.

```bash
cd backend/application-api
python3 scripts/local_demo.py
```

학습된 로컬 모델 artifact를 쓰고 싶다면 `LOCAL_ML_MODEL_PATH`에 **윈도 XGBoost**
아티팩트를 지정한다(현행 모델).

```bash
cd backend/application-api
LOCAL_ML_MODEL_PATH=../../ml/training-pipeline/artifacts/line-eye-latest/model_artifact.json \
python3 scripts/local_demo.py
```

데이터셋 위험 세션을 그대로 재생해 DANGER 승격·알림까지 검증하려면:

```bash
PYTHONPATH=<repo>/.vendor_ml \
python3 scripts/replay_session.py --src /tmp/port_mooring_eye_ae_dataset.csv
```

> 레거시 proxy 아티팩트(`artifacts/latest/`, hybrid)는 `LOCAL_ML_MODEL_VARIANT`
> (`hybrid`/`xgboost_candidate`)로 변형을 고를 수 있으나 현행 방법이 아니다
> (배경: [보관 문서](https://github.com/AWS-PBL-6/docs/blob/main/docs/archive/README.md)).

## 환경변수 (실제 AWS 연동 시)

| 변수 | 용도 |
| --- | --- |
| `LINES_TABLE`, `EVENTS_TABLE`, `ALERTS_TABLE` | DynamoDB 테이블명 (`LINES_TABLE`+`EVENTS_TABLE` 설정 시 DynamoDB 사용) |
| `CONNECTIONS_TABLE` | WebSocket 연결 ID 저장 테이블 (PK `connectionId`). 설정 시 연결이 DynamoDB에 영속화 |
| `WEBSOCKET_ENDPOINT` | 실시간 push 콜백 엔드포인트 (`CONNECTIONS_TABLE`와 함께 설정) |
| `SAGEMAKER_ENDPOINT` | 추론 엔드포인트 (동일 계정) |
| `SAGEMAKER_ASSUME_ROLE_ARN` | (선택) 엔드포인트가 다른 계정일 때만 필요. 단일 팀 계정에선 공란 |
| `LOCAL_ML_MODEL_PATH` | (로컬 전용) training-pipeline이 만든 JSON artifact 경로 |
| `LOCAL_ML_MODEL_VARIANT` | (로컬 전용) `hybrid` 또는 `xgboost_candidate` |
| `SNS_TOPIC_ARN` | 작업자 경보 발송 토픽 |
| `BEDROCK_MODEL_ID` | 경보 문장 생성 모델 |
| `AWS_REGION` | 기본 `ap-northeast-2` |

미설정 항목은 자동으로 mock/로컬 경로로 대체되므로, 필요한 서비스만 점진적으로
연결하면 된다.

### WebSocket 연결 영속화 (멀티-Lambda)

`$connect`를 처리하는 `websocket` Lambda와, 위험 상태를 push하는 `ingest`/`rest_api`
Lambda는 **서로 다른 프로세스**다. 따라서 연결 ID를 프로세스 메모리에 두면 서로 보이지
않는다. `CONNECTIONS_TABLE`을 설정하면 연결 ID가 DynamoDB에 저장되어 모든 Lambda가
같은 연결 목록을 공유한다.

- DynamoDB 저장소는 `LINES_TABLE`+`EVENTS_TABLE`가 설정될 때 활성화되므로, 세 Lambda
  **모두**에 `LINES_TABLE`, `EVENTS_TABLE`, `CONNECTIONS_TABLE`을 동일하게 지정한다.
- push 중 `410 Gone` 응답이 오면 해당 연결을 테이블에서 자동 삭제한다.
- 연결 테이블에 TTL 속성을 추가해 좀비 연결을 정리하는 것을 권장한다.

## 의존성

```bash
pip install -r requirements.txt
```

`boto3`는 Lambda 런타임에 기본 포함되며, 코드가 lazy import하므로 로컬 in-memory
경로는 별도 설치 없이 실행된다.
