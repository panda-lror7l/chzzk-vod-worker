# chzzk-vod-worker

치지직 다시보기(VOD)로 하는 일을 공개 GitHub Actions(무료·무제한)에서 돌리는 저장소입니다.

## 워크플로

- **`summarize.yml`** — 다시보기 한 편의 채팅·음성을 정리해 디스코드로 보냅니다. 개인 봇의 `/다시보기정리` 와 `/다시보기후기` 가 부릅니다.
  - `mode=auto`·`chat_only` 는 방송 요약을 보내고, `mode=cafe_review` 는 네이버 카페에 바로 붙여넣을 수 있는 후기 초안 `cafe_review_{videoNo}.txt` 를 파일로 첨부합니다.
- **`cut.yml`** — 다시보기에서 **마지막 10분**과 **시점 직전 120초 클립**을 1080p(가능한 최고 화질) `.mp4` 로 잘라 구글 드라이브에 올리고 디스코드 DM으로 파일명·링크·구간을 보냅니다. 개인 봇의 `/방종녹화` 와 클립 채널 이름 입력(120초 자동 컷)이 부릅니다.
- **`save-video.yml`** — X(트위터)·치지직 클립·유튜브·인스타그램 영상을 최고 화질 `.mp4` 로 내려받아 구글 드라이브 최상단의 플랫폼별 폴더(기본 `X` / `치지직 클립` / `YouTube` / `Instagram`)에 올리고 디스코드 DM으로 플랫폼·파일명·화질·용량·링크를 보냅니다. 개인 봇의 `/영상저장` 이 부릅니다.

Actions 탭에서 수동으로 실행(workflow_dispatch)할 수도 있습니다.

### `summarize.yml` 입력

| 이름 | 필수 | 설명 |
| --- | --- | --- |
| `video_no` | ✔ | 치지직 영상 번호 |
| `discord_channel_id` | ✔ | 결과를 보낼 디스코드 채널 (`dry_run=true` 면 형식만 맞으면 됨) |
| `mode` | | `auto`(기본) · `chat_only` · `cafe_review` |
| `tone` | | `cafe_review` 말투 — `담백한 팬 후기`(기본) · `감동/응원 느낌` · `짧고 굵은 핵심` |
| `requester_tag` / `status_message_id` | | 요청자 표시·진행 상황 메시지 id |
| `dry_run` | | `true` 면 디스코드로 보내지 않고 결과 파일만 만들어 artifact 로 올림 (`cafe_review` 검증용) |
| `force_local` | | Groq 없이 로컬 faster-whisper 로만 전사 |

#### `cafe_review` 후기 `.txt` 규칙

- `cafe_review_{videoNo}.txt` (UTF-8) 파일을 결과 메시지에 첨부합니다. 마크다운 기호(`**`, `##`, `---`, 백틱)와 과한 이모지 없이 순수 텍스트로 씁니다.
- 구성: `[제목 추천]` 3개 → `[본문]` (도입 → 방송 흐름·장면·코너 + `(01:23:45)` 타임스탬프 → 기억에 남은 멘트·채팅 반응 → 마무리) → `[참고 타임스탬프]`.
- 실제로 수집한 음성 전사 대본과 채팅 분석에 나온 내용만 씁니다. AI 호출이 실패하면 채팅 통계만으로 솔직하게 초안을 만듭니다.
- 결과는 진행 메시지(`1/4`~`4/4`)를 PATCH 로 고치며, `cafe_review` 에서는 전체 대본 KV 저장(`/vod-transcript`)을 하지 않습니다.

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
- 파일은 드라이브의 `치지직 방종녹화` 폴더에 올라갑니다. `member_name` 이 있으면 그 아래 `아라하시 타비` 처럼 멤버별 하위 폴더를 찾거나 만들어 그 안에 저장하고, 멤버 이름이 없으면 상위 폴더에 바로 저장합니다.
- `scripts/cut.py` 가 `video/mp4` progressive 스트림(오디오 포함) 중 가장 높은 화질을 골라 `ffmpeg -ss … -t … -i … -c copy` 로 재인코딩 없이 자릅니다. mp4 가 없으면 HLS 로 폴백합니다.
- 방종 직후 인코딩이 끝나기 전(`vodStatus: UPLOAD`, `inKey` 없음)에는 `liveRewindPlaybackJson` 의 라이브 되감기 HLS 에서 가장 높은 화질(마스터 목록의 1080p 변형)로 바로 자릅니다. 둘 다 아직 없으면 15초 간격으로 최대 `PLAYBACK_WAIT_SECONDS`(기본 600초) 동안 다시 확인합니다.

### `save-video.yml` 입력

| 이름 | 필수 | 설명 |
| --- | --- | --- |
| `platform` | | `x`(기본) · `chzzk` · `youtube` · `instagram`. 비어 있으면 `url` 로 자동 판별 |
| `url` | ✔ | 영상 주소 (플랫폼별 규칙은 아래) |
| `name` | | 저장할 파일 이름 (생략 시 플랫폼별 자동 이름) |
| `folder` | | 드라이브 최상단 폴더 이름 (비우면 플랫폼별 기본 폴더 — `X` · `치지직 클립` · `YouTube` · `Instagram`) |
| `discord_user_id` | | 결과 DM을 받을 사용자 ID (기본 `940763046463291472`) |
| `dry_run` | | `true` 면 다운로드·검증만 하고 업로드·DM 을 건너뜀 |

- **`x`** — `x.com/.../status/...`, `twitter.com`, `fxtwitter`·`vxtwitter` 등. `api.fxtwitter.com/<user>/status/<id>` 가 `formats` 중 가장 높은 비트레이트의 `mp4` 를 고르고(없으면 `m3u8` 을 `ffmpeg` 로 합침), 영상·GIF 가 여러 개면 번호를 붙여 전부 저장합니다. 자동 이름은 `@작성자 YYYY-MM-DD 요약.mp4`.
- **`chzzk`** — `chzzk.naver.com/clips/<clipUID>`. 공개 클립 API `service/v1/play-info/clip/{clipUID}` 와 네이버 VOD 재생 정보로 최고 화질의 `video/mp4`(오디오 포함)를 먼저 고르고, 없으면 HLS 를 받습니다. 자동 이름은 `치지직 <채널> <제목>.mp4`.
- **`youtube`** — `youtube.com/watch?v=…`, `youtu.be/…`, `youtube.com/shorts/…`, `m.youtube.com/…`. `yt-dlp` 로 1080p 에 가장 가까운 최고 화질을 골라 `mp4` 로 합칩니다(`res:1080,ext:mp4:m4a`, `--merge-output-format mp4 --remux-video mp4`). 유튜브가 봇 확인을 요구하면 그 사실을 DM 으로 알립니다. 자동 이름은 `<채널> <제목>.mp4`.
- **`instagram`** — `instagram.com/reel/…`, `/reels/…`, `/p/…`. `yt-dlp` 로 릴스·게시물 영상을 받습니다. 인스타그램이 로그인 없이는 내려주지 않으면 그 사실을 DM 으로 알립니다. 자동 이름은 `인스타그램 <계정> <첫 줄 요약>.mp4`.
- 최상단(`root`)의 `folder` 폴더(비우면 플랫폼별 기본 폴더)를 찾거나 만들어 그 안에 올립니다. 계정 선택·용량 부족 시 예비 드라이브 폴백은 `cut.yml` 과 같습니다.
- 완료·실패 DM에는 플랫폼명·파일명·화질·용량·드라이브 링크·폴더 링크·원본 링크가 들어갑니다.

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
