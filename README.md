# AE-Sentinel Backend

Application Account 기준 서버리스 백엔드 저장소다.

## 역할

- API Gateway + Lambda API
- IoT 이벤트 수신 및 검증
- SageMaker 추론 오케스트레이션
- DynamoDB 상태 저장
- SNS / WebSocket 전파

## 구조

```text
application-api/
  src/
    handlers/
    services/
    repositories/
    clients/
    models/
  tests/
infra/
  application-account/
```

## 계약 기준

- contracts canonical source: `AWS-PBL-6/docs`
- IoT 입력: `ae-feature-event.v1.json`
- ML 입출력: `inference-request.v1.json`, `inference-response.v1.json`
- UI push: `ws-risk-message.v1.json`
