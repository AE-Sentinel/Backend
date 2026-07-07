# application-api

Lambda handler 와 애플리케이션 서비스 코드를 둔다.

- `handlers/`: API Gateway, Lambda entrypoint
- `services/`: 오케스트레이션 및 비즈니스 로직
- `repositories/`: DynamoDB 접근
- `clients/`: SageMaker, SNS, WebSocket 등 외부 연동
- `models/`: 내부 도메인 타입, DTO
- `tests/`: 단위 및 계약 테스트
