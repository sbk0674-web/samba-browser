# 당근 직렬 실행 감시기

Python 표준 라이브러리만 사용한다. 이 폴더에서 실행한다. 실제 폰 작업은 Codex 작업자가 수행한다.

- 한 회차: `python supervisor.py --once`
- 계속 실행: `python supervisor.py`
- 상태 조회: `python supervisor.py --status`
- 안전 종료 요청: `python supervisor.py --stop`
- 장치 변경 없는 테스트: `python -m unittest discover -s scripts/daangn-supervisor -p test_supervisor.py`

계속 실행은 완료 후 최소 180초 간격이다. 오류 시 최대 16배 대기한다. `config.json`에서 간격, 경고 제한 시간, codex.cmd 절대 경로를 설정한다. 전용 작업자만 지원되는 gpt-6.1-sol 모델을 쓴다. 전역 모델 설정은 바꾸지 않는다. 현재 검증된 Codex 앱 내장 실행 파일을 절대 경로로 고정한다. 앱 업데이트로 경로가 없어지면 launch_failed로 멈춰 재시도하며, 임의의 실행 파일로 바꾸지 않는다. 숨김 창으로 실행하려면 PowerShell에서 실제 python.exe 절대 경로를 찾아 `Start-Process -FilePath <python.exe> -ArgumentList '<supervisor.py 절대경로>' -WindowStyle Hidden`을 쓴다.

상태·OS 잠금·종료표시·결과·최대 3MiB 회전 로그는 `%LOCALAPPDATA%/SAMBA/daangn-supervisor`에 저장한다. 현재 Windows 사용자와 SYSTEM만 접근하도록 설정한다. 로그/원본 결과에는 민감한 내용이 있을 수 있으므로 외부로 보내지 않는다. 모든 시각은 KST다.

STOP은 새 실행을 막고 실행 중 작업자가 끝나기를 기다린다. 재개는 `--status`와 기존 작업자 종료를 확인한 뒤 해당 폴더의 STOP 파일만 직접 삭제한다. 제한 시간을 넘겨도 작업자를 죽이지 않고 stalled로 계속 감시한다. 이전 작업자가 살아 있거나 중단된 실행의 소속이 불명확하면 새 작업을 막고 orphan_review_required를 남긴다. 이 경우 사람의 현재 프로세스/작업 결과 확인 후에만 상태를 복구한다. 오래됐다는 이유로 잠금을 삭제하지 않는다.

cycle_complete는 결과 JSON 형식이 검증됐다는 뜻이다. 실제 작업 성공 여부는 result.status와 등록/숨김/배지 수를 따로 확인한다. blocked/needs_assets는 업무 완료가 아니다. --status는 상태 조회만 하며 작업자를 실행하지 않는다.

원본 재고 어댑터 stock_bridge.py는 stock_api.py를 통해 배포된 `local-samba-api-1`의 오토튠 `MusinsaClient`와 동일한 API 세션으로 상품 상세 GET을 조회한다. 로컬 Docker 접근 권한과 실행 중인 서버 컨테이너가 필요하다. 서버 코드·쿠키·주문을 변경하지 않으며 상품 페이지/DOM을 열거나 구매 버튼을 누르지 않는다. 상품번호·SUCCESS·SALE/SOLDOUT·정확한 boolean isOutOfStock을 함께 검증하고 판매가능에는 양수 가격도 확인한다. 오토튠과 마찬가지로 최상위/가격의 isSale는 품절 판정에 사용하지 않는다. 오류/차단/응답 누락/상태 충돌은 미확인으로 남기며 브라우저 우회 재시도 없이 백오프한다. source_mode=musinsa_api를 영수증·원장·서비스 상태에 남긴다. Windows Docker 호출은 CREATE_NO_WINDOW로 콘솔창 없이 실행한다. `cycle_complete`/`traversal_complete`는 해당 회전에서 전체를 방문했다는 뜻이고, 재고 전부 확인 성공은 `all_verified=true`일 때만 말한다. `verified_count`는 이번 회전에서 판매가능/품절을 확정한 수이며, 불명확 건은 포함하지 않는다.

원본 전용 연속 실행: `stock_service.pyw` 또는 `stock_bridge.py --loop --count 15`를 실행한다. 상품별 직렬 API 요청 사이 최소0.2초, 한 배치 뒤5초, 한 바퀴 방문 완료 뒤180초 대기한다. 차단/오류는180초부터 최대30분까지 늘린다. `--stop-source`는 STOP_SOURCE만 만들고 현재 읽기 요청이 돌아온 후 새 상품 조회를 멈춘다. 재개 전 해당 서비스 종료를 확인하고 STOP_SOURCE만 제거한다. source-service-state.json에5초마다 KST heartbeat를 남긴다. source-service.lock으로 연속 실행과 --once를 함께 배제하며, 기존 stock-scan.lock도 유지한다. 기존 커서·원장·숨김 큐를 초기화하지 않는다. Codex MSIX에서 운영 상태를 읽을 때는 실제 UNC `\\localhost\C$\Users\canno\AppData\Local\SAMBA\daangn-supervisor`를 사용한다.
숨김 큐를 소비하는 작업자도 반드시 같은 runtime/hide-queue.lock의 ProcessLock을 얻고, 최신 hide-queue.json을 다시 읽고 자기 항목만 수정한 뒤 원자 저장하고 잠금을 반환한다. hidden_verified/protected_excluded를 되돌리지 않는다. 잠금 획득 실패 시 기다리거나 다음 회차로 넘기고 잠금을 지우지 않는다. 폰 실제 반영 확인 없이 hidden_verified로 바꾸지 않는다.
