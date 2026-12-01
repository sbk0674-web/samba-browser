# 폰 관제탑 (2026-11-30)

임성희폰(R5CR30LFATY) 같은 공용 폰을 하네스·SAMBA 브라우저·andrew·다른 PC·사람이 번갈아 쓰게 하는 열쇠 관리 서버.

- `arbiter.py` — 서버(표준 라이브러리만). 이 PC `0.0.0.0:47830`, 헤더 `X-Phone-Token`(열쇠 글: `C:\Users\canno\workspace\phone-locks\arbiter.token`).
  작업 스케줄러 `SambaPhoneArbiter`(로그온)가 `run-arbiter.ps1` 로 띄우고, 꺼지면 10초 뒤 다시 띄운다. 로그: `phone-locks\arbiter.log`.
- `phone_lock.py` — 클라이언트. **실제로 쓰는 판은 `C:\Users\canno\workspace\phone-locks\phone_lock.py`** 이고 여기는 기록용 사본이다(고치면 둘 다).
  관제탑이 꺼져 있으면 예전 파일 잠금(`phone-locks\<serial>.lock`)으로 돈다.
- 급한 순서: `pay`(결제 승인) > `human`(사람 — 폰 화면 진짜 터치를 `getevent` 로 감지하면 마지막 터치 뒤 1분) > `gift`(SSG 선물 수락) > `batch`(조회·AI).
  급한 순서는 열쇠가 비었을 때 누가 먼저 받나만 정한다. 한 번 받은 작업은 그 턴이 끝날 때까지 아무도 끼어들거나 빼앗지 못한다(2026-12-01).
  예외는 사람 손뿐 — 만지면 자동화가 손을 떼고 마지막 터치 뒤 1분 쉰다(결제 승인은 사람 쉼 중에도 받는다).
- 같은 프로세스(`이름:pid:스레드` 꼴 주인 이름의 pid 가 같음)는 같은 주인으로 본다 — 바깥 공용 잠금 안에서 하네스 잠금을 또 잡아도 막히지 않는다.
- 붙은 곳: 하네스 `ops/ssg_gift_accept.PhoneLock`(PHONE_BUSY), `ops/money_voucher_buy`(pay, 앱에 `leaseOwner` 전달),
  SAMBA 브라우저 `src/main/phone/arbiter.ts`(결제 승인 pay · AI 폰 도구 batch), andrew `phone.py`·`phone_board.py`.
- 열쇠는 폰(시리얼)마다 따로다. 하네스 파일 잠금도 폰별 — 기본 폰은 `samba-agent/phone.lock`, 다른 폰은 `phone-<시리얼>.lock`(2026-12-01 폰별).
  무신사머니 상품권 채우기를 다른 폰으로 하려면 `money_topup_fill --phone <시리얼>`(또는 환경변수 `SAMBA_PAY_PHONE`) —
  그 폰 열쇠만 쥐고, 앱 결제 승인도 그 폰에서(`phoneSerial`). 임성희폰 하네스 일(선물 수락·롯데ON 선물 송장)은 계속 돈다.
  그 폰의 사람 손 감지까지 하려면 관제탑 환경변수 `PHONE_ARBITER_WATCH=R5CR30LFATY,<시리얼>` 를 주고 관제탑을 다시 띄운다(기본은 임성희폰만).
- 다른 PC 앱은 `PHONE_ARBITER_URL=http://<이 PC>:47830`·`PHONE_ARBITER_TOKEN` 환경변수와 방화벽 47830 허용이 있어야 관제탑을 쓴다(아직 안 함).
