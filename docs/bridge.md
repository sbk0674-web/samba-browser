# 하네스 브릿지

SAMBA Browser 의 에이전트 도구를 로컬 HTTP 로 연다. 밖의 LangGraph 하네스(감독자·전문 에이전트)가 손발로 쓴다.

- 켜기: 설정 → 동작 → 하네스 브릿지. 포트 기본 47811, 토큰은 켤 때 자동 생성(복사 버튼, 새로 만들기).
- 바인딩: 127.0.0.1 만. 외부 접근 불가.
- 인증: 헤더 `X-Samba-Token`. 없거나 틀리면 401.

## 규약

- `GET /health` → `{ ok, tools[] }`
- `POST /tool/{name}` 본문 `{ "args": {...} }` → `{ ok, result, steps[] }`
  - `result` 는 채팅 AI 가 보는 것과 같은 도구 본문 문자열
  - `steps` 는 그 호출이 남긴 진행 로그(라벨·성공 여부)
- 오류: 401 토큰 / 404 없는 도구 / 400 JSON 아님·본문 오류 / 409 채팅 실행 중·다른 호출 중 / 504 90초 초과 / 413 본문 1MB 초과 / 500 도구 오류
- 제한 시간을 넘긴 호출은 504 로 답한 뒤에도 끝날 때까지 지켜보고, 그동안 새 호출은 409 다.

### 창 단위 호출(다중 창)

앱은 창이 여러 개일 수 있다(새 창·탭 분리). 헤더가 없으면 모든 탭 도구는 **기본 창**(가장 오래된 창, 보통 주문처리 창)에 작용한다.
다른 창을 쓰려면 창 번호를 헤더로 준다 — 주문처리 창에 탭이 생기면 안 되는 쪽(영상수익화 등)은 반드시 지정한다.

- `GET /windows` → `{ ok, windows: [{ id, name, title, tabs, primary }] }` (읽기 전용). `id` 는 재시작마다 바뀌고 `name`(별칭)은 유지된다
- `POST /windows` 본문 `{ "name": "video" }`(선택) → `{ ok, window: { id, name, … } }`. 같은 이름의 창이 있으면 그 창을 돌려준다(새로 만들지 않음)
- `POST /windows/close` 본문 `{ "id": 7, "name": "withdraw" }` → 자기 별칭 창 닫기. 번호와 별칭이 **둘 다** 맞아야 닫는다(재시작·청소로 번호가 바뀐 창은 404 `name_mismatch`/`not_found`). 창을 만들지 않는다. 기본 창·호출 진행 중인 창은 409(`primary`/`busy`). 남은 자동화 탭은 기본 창으로 옮기지 않고 함께 닫는다
- `POST /tool/{name}` 에 헤더 `X-Samba-Window: <id 또는 별칭>` → 그 창의 탭만 보고 만들고 바꾼다. 응답에 `window` 가 함께 온다
  - **별칭 권장**: `X-Samba-Window: video` 처럼 글자로 시작하는 이름(32자까지, `[A-Za-z][A-Za-z0-9_.-]*`). 그 이름의 창이 없으면 **그 이름으로 새 창을 만들어** 쓴다. 별칭은 user-tabs.json 에 창과 함께 저장돼 재시작 뒤에도 같은 창으로 이어진다
  - 번호는 있어야 한다(닫힌 번호 404). 모양이 틀리면 400. 도중에 창이 닫히면 도구 오류(500) — 다른 창으로 조용히 넘어가지 않는다
  - `X-Samba-Lane` 과 같이 쓸 수 있다(그 창 위의 레인 보기)

## 도구 이름

채팅 AI 와 동일: get_page, find_elements, screenshot, ocr, navigate, click, type, select, scroll,
dismiss_overlay, run_js, wait, new_tab, list_tabs, switch_tab, close_tab, list_accounts,
fill_secret, login, progress, remember_site, save_script, run_script, list_playbooks, update_playbook,
phone_*(폰 연결 시), phone_approve_payment(결제 배선 시). `done` 은 없다.

추가 도구:

- `upload_file` — 활성 탭의 `<input type=file>`(숨김 포함)에 이 PC 의 절대 경로 파일을 넣는다. 인자 `{ selector, paths[] }`
- `set_download_dir` — 웹페이지 다운로드를 저장할 폴더(절대 경로)를 지정한다. 지정 전에는 모든 다운로드가 막힌다. 인자 `{ path }`
- `list_downloads` — 받은 파일 기록(최근 순, 최대 50건). 읽기 전용에서도 쓸 수 있다
- `fetch_url` — 활성 탭 페이지 안에서 fetch(쿠키 포함)로 같은 출처/CORS 허용 URL 을 받는다. `save_to`(절대 경로)면 파일로 저장, 없으면 base64(1MB 이하). 최대 25MB. 인자 `{ url, save_to? }`

## 하네스 .env

```
SAMBA_BRIDGE_URL=http://127.0.0.1:47811
SAMBA_BRIDGE_TOKEN=<설정 카드에서 복사한 토큰>
```

## 주의

- **브릿지 토큰 보유자는 `upload_file` 로 이 PC 의 임의 파일을 웹사이트에 올릴 수 있고, `set_download_dir` 로 웹에서 파일을 받아 이 PC 의 원하는 폴더에 저장할 수 있다.** 브릿지에서는 확인 카드가 뜨지 않는다 — 토큰 보관에 특히 주의한다.
- 다운로드 폴더는 앱 재시작까지 유지되며 모든 탭에 적용된다.
- 브릿지 호출 중에는 채팅창 AI 실행이 거부된다(한 손발). 반대도 같다.
- 확인 카드는 뜨지 않는다(판단은 하네스가 한다). 캡차·2단계 인증은 도구가 `needs_user` 문자열을 돌려주니 하네스가 사람에게 넘긴다.
- 응답에 비밀값(비밀번호·키패드 값)은 없다 — 도구가 애초에 돌려주지 않는다.
- **브릿지를 켜면, 토큰을 쥔 하네스는 설정의 권한 모드(읽기 전용/가드/전체)와 무관하게 항상 전체 권한으로 동작한다.** 확인 카드가 뜨지 않으므로 클릭·입력·로그인·결제 비밀번호 입력까지 사람 개입 없이 그대로 실행된다. 토큰이 새어나가면 곧 이 PC 전체 권한이 새어나가는 것과 같다 — 토큰 보관에 주의한다. 설정의 권한 모드가 읽기 전용이면 브릿지 세션 자체를 열 수 없다(`createToolSession` 이 거부한다).

## 확인(curl)

```
curl -s -H "X-Samba-Token: <토큰>" http://127.0.0.1:47811/health
curl -s -X POST -H "X-Samba-Token: <토큰>" -H "content-type: application/json" -d "{\"args\":{}}" http://127.0.0.1:47811/tool/list_tabs
curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:47811/health   # 401
```
