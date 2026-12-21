# chzzk-vod-worker

치지직 다시보기(VOD)로 하는 일을 공개 GitHub Actions(무료·무제한)에서 돌리는 저장소입니다.

## 워크플로

- **`summarize.yml`** — 다시보기 한 편의 채팅·음성을 정리해 디스코드로 보냅니다. 개인 봇의 `/다시보기정리` 가 부릅니다.
- **`cut.yml`** — 다시보기에서 **마지막 10분**과 **시점 직전 120초 클립**을 1080p(가능한 최고 화질) `.mp4` 로 잘라 구글 드라이브에 올리고 디스코드 DM으로 파일명·링크·구간을 보냅니다. 개인 봇의 `/방종녹화` 와 클립 채널 이름 입력(120초 자동 컷)이 부릅니다.

Actions 탭에서 수동으로 실행(workflow_dispatch)할 수도 있습니다.

### `cut.yml` 입력

| 이름 | 필수 | 설명 |
| --- | --- | --- |
| `video_no` | ✔ | 치지직 영상 번호 |
| `jobs` | ✔ | 추출 구간 JSON — `[{"kind":"last10","start":3120,"duration":600},{"kind":"clip","start":30,"duration":120,"pointTime":"00:02:30"}]` (초) |
| `member_id` / `member_name` | | 알림·파일 이름에 쓰는 멤버 정보 |
| `video_title` / `broadcast_date` | | 알림 표시용 제목·KST 날짜(YYYY-MM-DD) |
| `discord_user_id` | | 결과 DM을 받을 사용자 ID (기본 `940763046463291472`) |
| `dry_run` | | `true` 면 추출만 하고 업로드·DM 을 건너뜀 |

### 구글 드라이브

- 기본 드라이브: `yongjiarc@gmail.com` → 남은 용량이 부족(파일 합계 + 200MB 여유)하면 자동으로 예비 `tabilove.0907.bboong@gmail.com` 으로 전환합니다.
- 파일은 드라이브의 `치지직 방종녹화` 폴더에 올라갑니다.
- `scripts/cut.py` 가 `video/mp4` progressive 스트림(오디오 포함) 중 가장 높은 화질을 골라 `ffmpeg -ss … -t … -i … -c copy` 로 재인코딩 없이 자릅니다. mp4 가 없으면 HLS 로 폴백합니다.

### 필요한 Secrets

| Secret | 쓰임 |
| --- | --- |
| `GROQ_API_KEY` / `GEMINI_API_KEY` | `summarize.yml` |
| `PANDA_BOT_TOKEN` | 디스코드 전송·진행 메시지·DM |
| `VOD_TRANSCRIPT_URL` / `VOD_TRANSCRIPT_SECRET` | `summarize.yml` 대본 저장 |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | 데스크톱 OAuth 클라이언트 `s10-drive-sync` |
| `GOOGLE_DRIVE_REFRESH_TOKEN` | 기본 드라이브(`yongjiarc@gmail.com`) OAuth refresh token |
| `GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP` | 예비 드라이브(`tabilove.0907.bboong@gmail.com`) OAuth refresh token |

### 테스트

```bash
python3 -m pytest -q tests
```
