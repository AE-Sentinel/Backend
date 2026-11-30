# 실시간 장력센서 역치 설정

- 서비스: `application-api/src/services/tension_control.py`
- 인증된 GET/PUT 라우트: `application-api/src/handlers/rest_api.py`
- 장력 수집: `handlers/tension.py`, `services/tension_ingest.py`
- 테스트: `application-api/tests/test_tension_control.py`
- 연결·권한·실물 검증·복구: [공통 운영 문서](https://github.com/AWS-PBL-6/docs/blob/feat/live-tension-thresholds/docs/operations/tension-threshold-controls.md)

이 브랜치는 2026-11-30 운영 REST Lambda에서 확인한 소스와 역치 설정 기능을 동기화한다. 기존 main(11/19)에는 Port-MIS·AI 대응 가이드 등의 의존 코드도 빠져 있어 application-api/src의 운영 소스를 함께 복원했다. 원본 Lambda ZIP에 비해 이 작업으로 배포한 변경은 rest_api.py와 tension_control.py 두 파일이다.

인프라 전체가 운영 계정과 동기화됐다는 뜻은 아니다. SAM 전체 배포 전에 기존 환경 변수·TensionIngest 리소스·AlertEmail 등을 반드시 대조한다. 이번 Git 업로드는 운영 재배포를 수행하지 않는다.

```powershell
$env:PYTHONPATH = (Resolve-Path application-api/src).Path
python -m unittest discover -s application-api/tests -p test_tension_control.py -v
```
