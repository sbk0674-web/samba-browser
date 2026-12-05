# 현재 인계와 증거 경로

2026-11-02 KST 재개. 과거 완료 수를 오늘 완료 수로 쓰지 말고 현재 폰·원상품 UI로 확인한다.

- 실행 상태는 `%LOCALAPPDATA%/SAMBA/daangn-supervisor/state.json`, 결과는 `last-result.json`. 회차별 자체 커서/원장을 보존해 매번 저장소 전체를 다시 탐색하지 않는다.
- 11/02 시작 전 ADB: 임귀태 R5CT33ZR53H USB, 김귀옥192.168.45.128:5555의 실제 serial R59RC04LJSE 연결 확인. 서병기 R3CW60F49RY는 연결 목록에 없었다. 매 회차 최신 연결을 확인한다. 임성희는 대상 제외.
- 임귀태=우리/com.pengyou.cloneapp 내부 지정 클론, 김귀옥=황놀, 서병기=앙그류. 현재 화면 계정 확인 필수. 임귀태를 공식 당근 앱으로 임의 대체하지 않는다.
- 공유잠금 C:/Users/canno/workspace/phone-locks의 이전 acquire는 원자적이지 않다. 없는 파일에 O_EXCL 등으로 획득하고 자기 것만 반환한다.
- 임귀태10/30 전환16 완료, 숨김3=보호6936295/관리7397563/미매핑 르무통. 준비source소진. output/register-imgwitae/20261030/current-worker-handoff.json 및 hidden15-scope.json, 같은 폴더의 편집·사진·검증 helper 참조. 고정 날짜/잠금 owner를 그대로 실행하지 않는다.
- 김귀옥10/30 신규20 완료 후 old6995862→new7615559 수정저장, 일일한도로 숨김 유지. 동일 글1281230387. 현재 재고·현재 계정·오늘 및 주간한도 확인 후 처리한다. old7041001→7615333은 준비만. output/register-kimguiok/20261030/replacements/result.json 참조.
- 서병기10/30 신규12 확정,7303207 제출불명확1(재등록 금지), 크록스270→7208363 동일1281159970 전환1확정. 나머지 준비6개와 숨김글 남음. output/register-seo-20261030/ journals/live 참고. 오래된 재고 근거로 등록하지 않는다.
- 품절보호6936295/7046744 변경금지. 7304314/7548702의 과거 품절은 새 확인 필요. .codex-remote-attachments/musinsa-<PID>/listing.json의 source_url/daangn_url 직접 매핑 사용.
- stock-monitor.mjs는 CUA 호출 모듈이다. 11/02 published_converted_verified도 포함하도록 수정·테스트6개 통과. 커서로 분할 점검하고 새 품절 발견 즉시 해당 글 숨김·확인, 전수 완료 여부 별도 기록.
- 배지 과거 보류는 부적합 사진 때문. 현재 사용자는 재개 지시. 적절한 실제 사진·사실 없이 게시하지 않는다. output/register-kimguiok/20261030/badge-result.json 및 community-result.json은 과거 증거. 조건 조회와 배지획득 구분.
- 여러 세션 미커밋 보존, 타프로세스 종료/전체덮기/앱재시작 금지. 사진 실제 검수태그/첫썸네일/정방향/정사각형/EXIF0 확인. 상품 확인을 위해 채팅을 열지 않는다.

11/02 13:17 보강: 실제 소스조회 stock_bridge.py 동작검증 완료. 로컬 브릿지 응답은 전체 snapshot/diff를 반환하면 잘리므로 URL/TITLE/정확 판매버튼/차단flag만 압축한다. enabled_snapshot CSS로 활성구매버튼 확인. 현재 canonical대상146개. runtime stock-known.json/hide-queue.json/stock-progress.json을 읽어 이어간다. hide-queue 값은 dict의 status를 확인하고 상태목록/메타데이터를 상품으로 세지 않는다. 첫2개7304314/7548702판매완료, 추가15개중14판정/1불명확·품절3개, 미숨김대기5개. 수치는후속결과로갱신해야한다. stock_bridge --once는15개후종료하므로 전체순회까지커서를이어실행한다. 폰잠금실패때문에이소스점검을멈추지않는다.
Windows 작업스케줄러 SambaDaangnSupervisor로 지속 실행/로그인후재개를등록했다. action은Python313/pythonw.exe와이폴더 supervisor.py,한실행만허용,최고권한요구없음. state.json heartbeat가실제process와다른오래된값으로남았던이력이있으므로실제명령줄·childPID·회차파일/소스보고진행을함께확인한다. 다른worker가활성중이면새것을시작하지않고,종료확인된자기감시기만안전복구한다.

11/02 13:31 확정 진단: Codex MSIX에서 일반 LOCALAPPDATA의 일부 기존 파일이 Packages/OpenAI.Codex_2p2nqsd0c76g0/LocalCache/Local/... 사본으로 리다이렉트되어 오래된 state/stock-progress/hide-queue가 보였다. 실제 예약작업 파일은 로컬 UNC \\localhost\C$\Users\canno\AppData\Local\SAMBA\daangn-supervisor 로 읽어야 한다. 정상실행중인 parent63980/source47160과 신선한 heartbeat를 확인했다. 오래된 사본 기준으로 재시작하지 않는다. 같은 파일의 Path.resolve()로 차이를 확인할 수 있다. 기존 source loop/폰 worker를 중복 실행하지 않는다.
임귀태 폰 메타데이터 함정: 13:29 현재 mCurrentFocus는 com.towneers.www/...MySalesActivity지만 mFocusedApp은 com.pengyou.cloneapp/com.bly.chaos.plugin.stub.ActivityStub$P0였다. 이는 지정 복제앱 안의 당근 화면일 수 있으므로 mCurrentFocus 문자열에 clone이 없다는 이유만으로 다른 계정이라고 단정하거나 매번 계정전환하지 않는다. 동일폰 잠금·serial·통화0·유휴·잠금화면 검증 후 현재판매관리에서 자기 프로필로 정상 뒤로 이동하여 우리 계정인지 실제 화면으로 확인할 수 있다. 채팅/예약/결제 화면이면 입력하지 않는다. 프레임 메타데이터만으로 계정 확인 완료라고도 하지 않는다.
