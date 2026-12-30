# chzzk-vod-worker

치지직 다시보기(VOD)로 하는 일을 공개 GitHub Actions(무료·무제한)에서 돌리는 저장소입니다.

## 워크플로

- **`summarize.yml`** — 다시보기 한 편의 채팅·음성을 정리해 디스코드로 보냅니다. 개인 봇의 `/다시보기정리` 와 `/다시보기후기` 가 부릅니다.
  - `mode=auto`·`chat_only` 는 방송 요약을 보내고, `mode=cafe_review` 는 네이버 카페에 바로 붙여넣을 수 있는 후기 초안 `cafe_review_{videoNo}.txt` 를 파일로 첨부합니다.
- **`cut.yml`** — 다시보기에서 **마지막 10분**과 클립을 1080p(가능한 최고 화질) `.mp4` 로 잘라 구글 드라이브에 올리고 디스코드 DM으로 파일명·링크·구간을 보냅니다. 같은 구간의 **리플레이 채팅**도 함께 내려받아 같은 멤버·날짜 폴더에 `<영상 파일명>_채팅.txt` 로 저장합니다. 개인 봇의 `/방종녹화` 와 클립 채널 이름 입력(직전 120초 자동 컷 · 이름+숫자 앞뒤 반반 자동 컷)이 부릅니다.
- **`save-video.yml`** — X(트위터)·치지직 클립·유튜브·인스타그램 영상을 최고 화질 `.mp4` 로 내려받아 구글 드라이브 최상단의 플랫폼별 폴더(기본 `X` / `치지직 클립` / `YouTube` / `Instagram`)에 올리고 디스코드 DM으로 플랫폼·파일명·화질·용량·링크를 보냅니다. 개인 봇의 `/영상저장` 이 부릅니다.
- **`record-space.yml`** — X 스페이스의 라이브 오디오를 실시간으로 녹음해 `.m4a` 로 `tabilove.0907.bboong@gmail.com` 구글 드라이브의 `X 스페이스 / <멤버명 or handle> / YYYY-MM-DD` 폴더에 올리고, 시작·완료·실패를 디스코드 DM으로 알립니다. 이어서 전사한 뒤 핵심 3줄과 타임스탬프를 개인 DM으로 한 번 더 보내고 전사본을 media-vault `transcripts/Spaces/<멤버>/<날짜>/` 에 보관합니다. 개인 봇의 `/스페이스감시` 와 Bot-Hosting 실시간 감시기, 영상저장 채널의 `x.com/i/spaces/...` 링크가 부릅니다.
- **`kaggle-highlight.yml`** — Kaggle 비공개 노트북(`tabilove0907/chzzk-highlight-transcriber-t4x2`, GPU T4 x2)을 `kaggle kernels push` 로 깨워 다시보기 한 구간을 전사·요약하고, 결과 5종(`summary.md` · `highlights.json` · `transcript.srt` · `transcript.json` · `chapters.json`)을 Modal media-vault 의 `transcripts/Chzzk/<채널>/<날짜>/` 에 올립니다.
- **`compress-old-clips.yml`** — 매일 **04:00 KST** (`cron '0 19 * * *'`) 에 3일(기본 72시간) 이상 지난 치지직 클립을 찾아 재인코딩해 용량을 줄입니다 (아래 참고).
- **`collect-x-clips.yml`** — 매일 **07:00 KST** (`cron '0 22 * * *'`) 에 멤버별 X 클립 해시태그를 검색해 클립 메타데이터만 모으고 `x-clips-data` 브랜치의 `clips.json` 으로 저장합니다. 자동 실행은 멤버당 **최신 1페이지(`max_pages` 기본 1)** 만 보고 멤버 사이 180~190초(약 3분)·요청 사이 2.5~4.5초 쉬며, 영상 파일은 내려받지 않습니다. `x-clips` 사이트(`https://panda-lror7l.github.io/x-clips/`)가 이 파일을 읽어 보여 줍니다. Actions 탭에서 `retention_days`·`max_pages`·`members` 를 바꿔 수동 실행할 수도 있습니다.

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

#### 전사 정확도 · 환각 제거

- **Groq Whisper 모델 순서**: `whisper-large-v3` 를 먼저 쓰고, 429 한도에 걸리면 `whisper-large-v3-turbo` 로 자동 폴백합니다.
- **방송별 `prompt` 힌트**: 채널명·방송 제목(장식·특수문자 제거)·스텔라이브 멤버 15명 이름·팬덤 이름·용어를 300자 이내 한국어 문장으로 만들어 Groq `prompt` 와 로컬 `initial_prompt` 로 전달합니다.
- **무음 환각·반복 루프 제거**: `no_speech_prob`(> 0.6)와 `avg_logprob`(< -1.0), `compression_ratio`(> 2.4) 로 저신뢰 세그먼트를 거르고, `다음 영상에서 만나요` · `이 시각 세계였습니다` · `시청해 주셔서 감사합니다` · `구독과 좋아요` · `MBC/KBS/SBS 뉴스` · `자막 제공` · `영상 편집` 같은 대표 환각 문구를 단독·짧은 줄일 때만 제거합니다. 연속 동일 문장, 1~2글자 감탄사 도배, `A B A B` 같은 짧은 반복 루프도 한 번만 남깁니다.
- **로컬 faster-whisper 폴백**: `condition_on_previous_text=False`, `repetition_penalty=1.1`(지원 안 하면 자동 생략), `vad_filter=True` + `vad_parameters={"min_silence_duration_ms": 500}`, `no_speech_threshold=0.6`, `log_prob_threshold=-1.0`, `compression_ratio_threshold=2.4`. 기본 모델은 `small` 그대로이고 `LOCAL_WHISPER_MODEL` 환경변수로 `medium` 등으로 바꿀 수 있습니다.

#### `cafe_review` 후기 `.txt` 규칙

- `cafe_review_{videoNo}.txt` (UTF-8) 파일을 결과 메시지에 첨부합니다. 마크다운 기호(`**`, `##`, `---`, 백틱)와 과한 이모지 없이 순수 텍스트로 씁니다.
- 구성: `[제목 추천]` 3개 → `[본문]` (도입 → 방송 흐름·장면·코너 + `(01:23:45)` 타임스탬프 → 기억에 남은 멘트·채팅 반응 → 마무리) → `[참고 타임스탬프]`.
- 실제로 수집한 음성 전사 대본과 채팅 분석에 나온 내용만 씁니다. AI 호출이 실패하면 채팅 통계만으로 솔직하게 초안을 만듭니다.
- 결과는 진행 메시지(`1/4`~`4/4`)를 PATCH 로 고치며, `cafe_review` 에서는 전체 대본 KV 저장(`/vod-transcript`)을 하지 않습니다.

### `cut.yml` 입력

| 이름 | 필수 | 설명 |
| --- | --- | --- |
| `video_no` | ✔ | 치지직 영상 번호 |
| `jobs` | ✔ | 추출 구간 JSON — `[{"kind":"last10","start":3120,"duration":600},{"kind":"clip","start":30,"duration":120,"pointTime":"00:02:30"}]` (초). 앞뒤 반반 클립은 `{"kind":"clip","mode":"center","pointTime":"00:10:00","pointSec":600,"beforeSec":180,"afterSec":180,"durationSec":360}` — `cut.py` 가 `start = max(0, point − before)`, `end = min(영상 길이, point + after)` 로 계산합니다 |
| `member_id` / `member_name` | | 알림·파일 이름에 쓰는 멤버 정보 |
| `video_title` / `broadcast_date` | | 알림 표시용 제목·KST 날짜(YYYY-MM-DD) |
| `discord_user_id` | | 결과 DM을 받을 사용자 ID (기본 `940763046463291472`) |
| `dry_run` | | `true` 면 추출만 하고 업로드·DM 을 건너뜀 |

### `compress-old-clips.yml` — 3일 지난 치지직 클립 자동 압축

매일 **04:00 KST**(`0 19 * * *`) 에 돌고, Actions 탭에서 수동(`workflow_dispatch`)으로도 실행할 수 있습니다.

| 이름 | 필수 | 설명 |
| --- | --- | --- |
| `days` | | `createdTime` 기준 며칠 이상 지난 클립을 대상으로 할지 (기본 `3` = 72시간) |
| `dry_run` | | `true` 면 대상 목록·예상 절감량만 출력하고 다운로드·압축·교체·DM 을 건너뜀 |

- **스캔 범위**: 기본 드라이브(`yongjiarc@gmail.com`)와 설정돼 있으면 예비 드라이브(`tabilove.0907.bboong@gmail.com`)의 최상단 **`치지직 방종녹화`** 폴더와 그 하위 멤버 폴더·멤버별 날짜 폴더(`YYYY-MM-DD`)를 재귀적으로 훑어 안의 `.mp4` 만 봅니다. `X` · `YouTube` · `Instagram` 등 다른 최상단 폴더는 열지 않습니다.
- **대상**: `createdTime` 이 `days` 이상 지난 **클립** 만 압축합니다. 전체녹화(파일명에 `마지막10분` · `방종녹화` · `전체녹화` 포함)는 건드리지 않고, `appProperties.compressed == "true"` 이거나 파일명이 `[압축]` 으로 끝나는 이미 압축된 파일은 건너뜁니다.
- **재인코딩**: `ffmpeg -c:v libx264 -preset medium -crf 28 -pix_fmt yuv420p -movflags +faststart` (오디오는 원본이 128k 이하면 copy, 아니면 AAC 128k). 구글 드라이브 웹·iOS 어디서나 바로 재생되는 표준 mp4 입니다.
- **교체 규칙**: `ffprobe` 로 영상·오디오 스트림과 길이(±2초 이내)를 확인하고 **15% 이상 작아졌을 때만** 같은 폴더에 `<원래 이름> [압축].mp4` 로 올립니다(`appProperties: { compressed: "true", original_bytes: "..." }`). 드라이브가 알려 주는 크기·MD5 가 로컬과 같을 때만 원본을 **휴지통**(`trashed: true`, 30일 복구 가능)으로 옮기고 영구 삭제는 하지 않습니다.
- **알림**: 압축 건수·절감 MB·실패 건수를 디스코드 주인 DM 으로 요약합니다. 대상이 0건이면 조용히 끝냅니다. `dry_run=true` 때는 DM 을 보내지 않습니다.

### 구글 드라이브

- 기본 드라이브: `yongjiarc@gmail.com` → 남은 용량이 부족(파일 합계 + 200MB 여유)하면 자동으로 예비 `tabilove.0907.bboong@gmail.com` 으로 전환합니다.
- 파일은 드라이브의 `치지직 방종녹화` 폴더에 올라갑니다. `member_name` 이 있으면 그 아래 `아라하시 타비` 처럼 멤버별 하위 폴더를 찾거나 만들고, 그 안에 다시 `2026-12-21` 처럼 날짜(`BROADCAST_DATE` 우선, 없으면 영상 `publishDate`, 그것도 없으면 KST 오늘) 폴더(`YYYY-MM-DD`)를 찾거나 만들어 저장합니다. 멤버 이름이 없으면 상위 폴더에 바로 저장합니다.
- `scripts/cut.py` 가 `video/mp4` progressive 스트림(오디오 포함) 중 가장 높은 화질을 골라 `ffmpeg -ss … -t … -i … -c copy` 로 재인코딩 없이 자릅니다. mp4 가 없으면 HLS 로 폴백합니다.
- **채팅 저장**: 각 구간(마지막 10분·직전 120초·앞뒤 반반)의 리플레이 채팅을 치지직 공개 VOD 채팅 API(`service/v1/videos/{videoNo}/chats?playerMessageTime=…`, `nextPlayerMessageTime` 페이징)로 모아 같은 폴더에 `<영상 파일명>_채팅.txt` 로 올립니다. 형식은 상단에 방송 제목·영상 링크·구간·총 메시지 수, 아래 각 줄이 `[HH:MM:SS] 닉네임: 내용`(영상 기준 시각 · 후원은 `[후원 10,000원]` 병기 · 일반 채팅과 치즈 후원만, 구독 알림·시스템·빈 메시지 제외). 채팅 조회는 구간당 최대 40초·200페이지까지만 시도하며, API 실패·타임아웃·0건·txt 업로드 실패가 있어도 경고 로그만 남기고 영상 mp4 저장과 작업 성공은 그대로 진행합니다. 완료 DM의 해당 영상 줄 아래에 `💬 채팅 N개 · 기록` 링크를 붙입니다.
- 방종 직후 인코딩이 끝나기 전(`vodStatus: UPLOAD`, `inKey` 없음)에는 `liveRewindPlaybackJson` 의 라이브 되감기 HLS 에서 가장 높은 화질(마스터 목록의 1080p 변형)로 바로 자릅니다. 둘 다 아직 없으면 15초 간격으로 최대 `PLAYBACK_WAIT_SECONDS`(기본 600초) 동안 다시 확인합니다.
- **라이브 되감기 HLS 헬스체크**: 라이브가 막 끝난 직후 CDN 이 잠깐 403·빈 재생 목록을 돌려주면(ffmpeg code 183 = Invalid data) 8개 작업이 한꺼번에 실패할 수 있습니다. 그래서 추출 전에 마스터 목록 200 → 가장 높은 화질 변형 목록 200 → 세그먼트 줄 1개 이상을 미리 확인하고, 아직 안 열리면 15초 간격으로 메타를 다시 받아 새 토큰의 HLS 를 다시 확인하며 최대 `LIVE_REWIND_WAIT_SECONDS`(기본 1200초) 동안 기다립니다. 기다리는 사이 다시보기 인코딩이 끝나 `inKey` 가 생기면 mp4 소스로 자동 전환합니다. 추출 도중 일시적으로 실패한 구간은 HLS 상태를 다시 확인한 뒤 최대 2라운드(라운드당 최대 300초 대기) 재시도하고, 끝까지 안 되면 어떤 이유로 실패했는지 DM 으로 알립니다. `rewrite_playlist` 도 빈 목록·마스터 목록만 남은 경우를 미리 걸러냅니다.
- **ffmpeg 8 `extension_picky` 우회**: 라이브 되감기 세그먼트는 fMP4 인데 확장자가 `.m4v` 라서, ffmpeg 8.0.x(우분투 resolute 의 `8.0.1`)의 hls demuxer 가 `Extension ... mismatches allowed extensions` → `Invalid data found`(code 183) 로 거절합니다(9.x 에서 mov 확장자 목록에 `m4v` 가 추가돼 해결). ffmpeg 가 hls demuxer `extension_picky` 옵션을 지원하면(`ffmpeg -h demuxer=hls` 로 확인) 입력 옵션 `-extension_picky 0` 을 붙여 자릅니다. ffmpeg stderr 마지막 줄들도 실패 로그·DM 에 남깁니다.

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
- **아이폰 호환 H.264 자동 변환** — 내려받은 영상을 `ffprobe` 로 비디오·오디오 코덱과 `pix_fmt` 를 확인해, 이미 `h264` + `yuv420p` + `aac` 이면 재인코딩하지 않고 그대로 둡니다(moov 가 mdat 뒤에 있으면 재인코딩 없이 `+faststart` 로 재포장). 아니면 `ffmpeg -c:v libx264 -preset fast -crf 23 -pix_fmt yuv420p` 로 바꾸고 오디오는 `aac` 면 그대로 복사, 아니면 `aac 128k` 로 변환하며 `+faststart` 를 붙입니다. 바꾼 파일은 같은 이름으로 교체하고, `dry_run` 에서도 변환을 돌려 결과의 `h264[].action`(`kept` · `transcoded` · `remuxed` · `audio` · `probe_failed` · `failed`)으로 남깁니다.
- 최상단(`root`)의 `folder` 폴더(비우면 플랫폼별 기본 폴더)를 찾거나 만들어 그 안에 올립니다. 계정 선택·용량 부족 시 예비 드라이브 폴백은 `cut.yml` 과 같습니다.
- 완료·실패 DM에는 플랫폼명·파일명·화질·용량·드라이브 링크·폴더 링크·원본 링크가 들어갑니다.

### `record-space.yml` 입력

| 이름 | 필수 | 설명 |
| --- | --- | --- |
| `space_url` | ✔ | X 스페이스 주소 또는 ID (`https://x.com/i/spaces/...`) |
| `member` | | 멤버 이름 또는 @핸들 (드라이브 폴더·DM 표시용, 비우면 호스트 핸들) |
| `timeout_minutes` | | 최대 녹음 시간(분, 1~345 — 기본 `345` = 5시간 45분) |
| `dry_run` | | `true` 면 쿠키·메타·스트림 확인만 하고 녹음·업로드·DM 은 건너뜀 |

- **인증 쿠키**: X 내부 API(`AudioSpaceById` · `live_video_stream/status`)는 로그인 쿠키가 필요합니다. `X_AUTH_TOKEN`(auth_token) · `X_CT0`(ct0) 는 GitHub Secrets 에만 두고, 스크립트는 0600 권한의 임시 Netscape `cookies.txt` 로만 써서 작업이 끝나면 바로 지웁니다(로그·저장소에 남기지 않음).
- **녹음 방식**: X 내부 API로 메타·라이브 HLS 스트림을 찾고(cjmaxik/twspace-dl 흐름 — 실패하면 `yt-dlp` 폴백) `ffmpeg` 로 스페이스가 끝날 때까지 또는 `timeout_minutes` 상한까지 AAC `.m4a` 로 녹음합니다. 상한에 닿아도 그때까지 녹음한 파일을 마무리해 업로드합니다.
- **드라이브**: `X 스페이스` 아래 멤버명(또는 호스트 핸들) 폴더 → KST `YYYY-MM-DD` 폴더에 올립니다. X 스페이스 녹음은 **`tabilove.0907.bboong@gmail.com` 계정 전용**이라 `GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP` 만 사용합니다(다른 계정의 드라이브로 넘기지 않고, 토큰이 없거나 다른 계정이거나 용량이 부족하면 명확한 실패 DM 으로 멈춥니다).
- **Modal media-vault(비공개 보관함)**: 드라이브 업로드와 별개로 같은 `.m4a` 를 `https://tabilove-0907-bboong--media-vault-api.us-east.modal.run` 의 `spaces/<멤버>/<YYYY-MM-DD>/<파일명>` 에도 올립니다(`MEDIA_VAULT_TOKEN` Bearer). media-vault 는 경로 조각을 200바이트로 제한해 파일명이 길면 그 한도에 맞게 줄이고, 업로드 응답의 `sha256`·`size` 로 바이트를 확인합니다. 드라이브와 media-vault 는 서로 독립이라 한쪽이 실패해도 다른 쪽 저장은 그대로 진행하고 완료 DM 에 어느 쪽이 실패했는지 적습니다(둘 다 실패해야 실패). `MEDIA_VAULT_TOKEN` 이 없으면 media-vault 업로드만 건너뜁니다.
- **알림**: 녹음 시작(`🎙️ 스페이스 녹음 시작 · <멤버>`) · 완료(드라이브 파일·폴더 링크, media-vault 경로, 길이, 용량) · 실패(쿠키 미설정/만료, 이미 끝난 스페이스, ffmpeg 오류 등 한국어 이유)를 DM으로 보냅니다.
- **전사·3줄 요약 DM (`scripts/space_summary.py`)**: 녹음·업로드가 끝나면 같은 작업에서 이어서 돌며, `record_space.py` 가 남긴 결과 JSON(`SPACE_RESULT_FILE`)을 읽습니다.
  - 오디오는 media-vault `/stream`(없으면 드라이브 파일)에서 받아 Modal `space-transcriber`(`faster-whisper large-v3-turbo`, T4)로 전사합니다. 150MB 를 넘으면 `ffmpeg` 로 모노 저비트레이트 AAC 로 줄여 보내고, 일시 오류(429·5xx·네트워크)는 최대 3번 재시도합니다.
  - 결과 3종(`summary.md` · `transcript.json` · `transcript.srt`)을 media-vault `transcripts/Spaces/<멤버>/<YYYY-MM-DD>/` 에 올려 `sha256`·`size` 를 확인합니다.
  - `GROQ_API_KEY` 가 있으면 Groq 로 핵심 3줄 + 바로 듣기 좋은 구간 2~3개(타임스탬프)를 요약하고, 키가 없거나 실패하면 시작·중반·후반 대표 구간과 키워드로 규칙 기반 요약을 만듭니다.
  - 지용님 개인 디스코드 DM 한 통(`📝 스페이스 3줄 요약 · <멤버>`)으로만 핵심 3줄·타임스탬프·드라이브/media-vault/전사본 경로를 보냅니다. 제목에 `(녹음X)` 같은 비공개 표시가 있으면 비공개 안내 1줄을 덧붙입니다.
  - `SPACE_TRANSCRIBER_API_TOKEN` · `MEDIA_VAULT_TOKEN` 이 없으면 조용히 건너뛰고, 전사·요약이 실패해도 녹음·업로드 성공과 기존 완료 DM 은 그대로 유지됩니다(`continue-on-error: true`).
- **지원 범위**: 지금 라이브 중인 스페이스만 녹음합니다. 이미 끝난 스페이스의 다시듣기(아카이브)는 지원하지 않습니다.

### `kaggle-highlight.yml` 입력 — Kaggle 무료 GPU 하이라이트·전사·요약

Kaggle 비공개 노트북 **`tabilove0907/chzzk-highlight-transcriber-t4x2`**(GPU T4 x2 · Internet ON)를 `kaggle kernels push` 로 깨워 치지직 다시보기 한 구간을 전사·요약하고, 결과 5종(`summary.md` · `highlights.json` · `transcript.srt` · `transcript.json` · `chapters.json`)을 Modal media-vault 의 `transcripts/Chzzk/<채널>/<YYYY-MM-DD>/` 에 올립니다. Kaggle GPU 는 계정당 주 30시간 무료입니다.

| 이름 | 필수 | 설명 |
| --- | --- | --- |
| `vod_ids` | ✔ | 치지직 다시보기 번호 (쉼표 구분, 예: `16897093` 또는 `16897093,16897094`) |
| `time_start` | | 정리 시작 (`HH:MM:SS` 또는 초, 비우면 처음부터) |
| `time_end` | | 정리 끝 (`HH:MM:SS` 또는 초, 비우면 끝까지) |
| `top_k` | | 하이라이트 개수 1~30 (기본 `15`) |
| `upload_to_media_vault` | | 결과를 media-vault `transcripts/Chzzk/<채널>/<날짜>/` 에 올리기 (기본 `true`) |
| `timeout_minutes` | | Kaggle 완료까지 최대 대기(분, 1~90 — 기본 `25`) |
| `resume_version` | | 이미 push 돼 대기·실행 중인 Kaggle 버전 번호를 이어서 기다리기 (예: `1` — 새로 push 안 함, 비우면 새로 push) |

- **동작**: `scripts/dispatch_kaggle_highlight.py` 가 `kaggle/chzzk-highlight-transcriber/chzzk_highlight_transcriber.ipynb` 사본의 설정 셀 `CHZZK_OVERRIDE = {...}` 한 줄만 바꿔 임시 폴더에 쓰고 `kaggle kernels push` 합니다. 저장소의 노트북 원본·`kaggle-notebooks/` 원본은 바뀌지 않습니다.
- **항상 Private**: `kaggle/chzzk-highlight-transcriber/kernel-metadata.json` 의 `is_private: true` · `enable_gpu: true` · `enable_internet: true` · `machine_shape: "NvidiaTeslaT4"`(GPU T4 x2)를 push 전에 검증하고, 하나라도 어긋나면 push 하지 않고 멈춥니다.
- **대기·다운로드**: push 가 돌려준 버전(`vN`)을 고정해 25초 간격으로 `kaggle kernels status` 를 확인하고(기본 25분, 최대 90분 대기), 끝나면 `kaggle kernels output` 으로 결과를 `kaggle-output/` 에 내려받아 필수 파일 5종이 비어 있지 않은지 확인합니다. zip 만 있으면 안전하게 풀어서 찾습니다. Kaggle GPU 대기열이 길어 시간 초과되면, 그 실행이 남긴 버전 번호를 `resume_version` 에 넣고 `timeout_minutes=90` 으로 다시 돌리면 새 GPU 실행 없이 그 버전을 이어서 기다립니다.
- **media-vault 업로드**: `MEDIA_VAULT_TOKEN` Bearer 로 `POST /upload` — 노트북이 아니라 Actions 안에서만 토큰을 씁니다(노트북에는 media-vault 토큰을 넣지 않음). 폴더는 `transcript.json` 의 채널명·방송일로 정하고(`transcripts/Chzzk/아카네 리제/2026-12-28`), 파일마다 응답의 `sha256`·`size` 가 로컬과 같은지 확인합니다. 같은 채널·날짜에 다시 올리면 같은 이름의 파일을 덮어씁니다.
- **요약**: 결과(입력값·Kaggle 버전/URL·대기 시간·GPU·파일 목록·media-vault 업로드 sha256 확인·남은 GPU 쿼터)를 `GITHUB_STEP_SUMMARY` 에 한국어로 적고, `kaggle-output/` 를 artifact 로 올립니다(14일 보관).
- **로컬 미리보기**: `python3 scripts/dispatch_kaggle_highlight.py --vod-ids 16897093 --time-start 2:26:44 --time-end 2:34:42 --top-k 5 --dry-run` (push 없이 패치된 설정만 확인).
- **노트북 훅**: 수동 실행 때는 설정 셀의 `CHZZK_OVERRIDE = {}` 가 빈 딕셔너리라 기존처럼 2번 셀 기본값(`VOD_IDS` · `TIME_START` · `TIME_END` · `TOP_K_HIGHLIGHTS`)을 그대로 쓰면 됩니다.

### 필요한 Secrets

| Secret | 쓰임 |
| --- | --- |
| `KAGGLE_API_TOKEN` | `kaggle-highlight.yml` — Kaggle API 토큰(`tabilove0907`). `kaggle kernels push/status/output` 인증에만 씀 |
| `GROQ_API_KEY` / `GEMINI_API_KEY` | `summarize.yml` · `record-space.yml`(스페이스 3줄 요약 — 없으면 규칙 기반 요약) |
| `PANDA_BOT_TOKEN` | 디스코드 전송·진행 메시지·DM (`compress-old-clips.yml` 요약 DM 포함) |
| `VOD_TRANSCRIPT_URL` / `VOD_TRANSCRIPT_SECRET` | `summarize.yml` 대본 저장 |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | 데스크톱 OAuth 클라이언트 `s10-drive-sync` |
| `GOOGLE_DRIVE_REFRESH_TOKEN` | 기본 드라이브(`yongjiarc@gmail.com`) OAuth refresh token |
| `GOOGLE_DRIVE_REFRESH_TOKEN_BACKUP` | `tabilove.0907.bboong@gmail.com` OAuth refresh token — `X 스페이스` 녹음 전용(다른 워크플로에서는 예비 드라이브) |
| `X_AUTH_TOKEN` / `X_CT0` | `record-space.yml`·`collect-x-clips.yml` — X 인증 쿠키(`auth_token` · `ct0`) |
| `MEDIA_VAULT_TOKEN` | `record-space.yml` · `kaggle-highlight.yml` — Modal media-vault Bearer 토큰(Modal Secret `space-transcriber-auth` 의 `SPACE_TRANSCRIBER_API_TOKEN` 과 같은 값). 비공개 보관함 `spaces/<멤버>/<날짜>/` · `transcripts/Chzzk/<채널>/<날짜>/` · `transcripts/Spaces/<멤버>/<날짜>/` 업로드에만 씀 |
| `SPACE_TRANSCRIBER_API_TOKEN` | `record-space.yml` — Modal `space-transcriber` Bearer 토큰(선택). 비어 있으면 같은 값인 `MEDIA_VAULT_TOKEN` 을 씀 |

### 테스트

```bash
python3 -m pytest -q tests
```
