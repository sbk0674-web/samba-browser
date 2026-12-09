"""계정 이름 → 브라우저 프로필 이름(한 계정 = 프로필 하나).

키마스터 계정 이름이 사이트마다 다르다 — 무신사는 아이디('hwangnol06'), 29CM 는 이메일('hwangnol06@naver.com').
이 이름을 그대로 프로필로 넘기면 앱이 처음 보는 이름마다 새 프로필 폴더를 만들어 같은 사람이 두 프로필로
갈라진다(실기 2026-12-09: 29CM 결제는 ws1-hwangnol06@naver.com, 무신사는 ws1-hwangnol06 — 사장님이 한쪽에서
페이코 인증을 해도 다른 쪽 결제가 계속 멈췄다). 29CM 는 무신사 통합계정이라 아이디 프로필 하나로 충분하다.

로그인 비밀번호 조회(accountLabel)는 키마스터 이름 그대로 쓴다 — 여기서 바꾸는 것은 프로필 이름뿐이다.
"""


def profile_of(account: object) -> str:
    """'아이디@도메인' 이면 아이디만, 아니면 그대로(앞뒤 공백 제거)."""
    text = str(account or '').strip()
    if '@' in text:
        local = text.split('@', 1)[0].strip()
        if local:
            return local
    return text


def same_profile(a: object, b: object) -> bool:
    """두 이름이 같은 프로필을 가리키는가(이메일형·아이디형을 같게 본다, 대소문자 무시)."""
    return profile_of(a).lower() == profile_of(b).lower()
