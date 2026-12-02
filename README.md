# scr-replay-collector
StarCraft: Remastered local API replay collector for tracked players

현재 단계(Step 1): `StarCraft.exe`가 Battle.net 로그인 후 여는 로컬 웹 서버 포트를 자동 감지하고
`/web-api/v1/gateway`(실패 시 `/v1/gateway`)로 연결을 확인합니다. (Python 3.10+, 표준 라이브러리만 사용)

## 실행 (Windows)

스타크래프트 리마스터를 실행하고 Battle.net에 로그인한 상태에서:

```
set PYTHONPATH=src
python -m scr_collector check            # 포트 자동 감지
python -m scr_collector check --port 50123   # 포트 직접 지정
```

출력 예:

```
감지된 포트: 50123
게이트웨이 수: 5
- U.S. West (id=10, region=usw): online_users=501
- U.S. East (id=11, region=use): online_users=62
- Europe (id=20, region=eu): online_users=167
- Korea (id=30, region=kr): online_users=16596
- Asia (id=45, region=asia): online_users=507
```

`StarCraft.exe`가 없거나 포트를 찾지 못하면 한국어 오류 메시지를 출력하고 종료 코드 1로 끝납니다.

## Step 2: 한 플레이어의 최근 래더 매치와 리플레이 URL

`--toon`에 닉네임을 지정하면 `/web-api/v2/aurora-profile-by-toon/{toon}/{gateway}?request_flags=scr_profile`
한 번의 요청으로 `replays`(GCS `.replay` 직접 URL)와 `game_results`(결과/플레이어)를 가져와
`match_guid`로 합친 뒤 최신순으로 출력합니다. 시즌 ID나 매치별 추가 요청은 필요 없습니다.
(`.replay` 파일 다운로드/저장은 하지 않습니다.)

```
python -m scr_collector matches --toon <닉네임>                       # 기본: gateway 30(Korea), 최근 5건
python -m scr_collector matches --toon <닉네임> --gateway 30 --limit 10 --port 50123
python -m scr_collector matches --toon <닉네임> --raw                 # aurora-profile 원본 JSON 출력
```

출력 예:

```
최근 매치 2건 (toon=oooweiwei, gateway=30)
매치 MM-44DC52CE-EE40-11F1-8309-FA167BDDA520 | 맵=Backrooms 1.1 | 플레이어=oooweiwei(Z) vs PlutoV2.0(Z) | 결과=win | 리플레이: https://storage.googleapis.com/starcraft-user-uploads-prod/S1-replays/2026/05/abc.replay
매치 MM-11111111-EE40-11F1-8309-FA167BDDA520 | 맵=Circuit Breaker | 플레이어=Other(P) vs OOOWEIWEI(T) | 결과=loss | 리플레이: https://storage.googleapis.com/starcraft-user-uploads-prod/S1-replays/2026/05/mid.replay
```

- 맵 이름의 StarCraft 색상 제어 문자(`\x07` 등)는 제거됩니다. 결과는 `game_results`에 없으면 생략됩니다.
- 플레이어를 찾지 못하거나(HTTP 404) 요청에 실패하면 한국어 오류를 stderr로 출력하고 종료 코드 1로 끝납니다.

## Step 3: 리플레이 다운로드와 SQLite 중복 방지 (한 플레이어)

`download`는 Step 2와 같은 방식으로 최근 리플레이를 조회한 뒤, 아직 받지 않은 매치만
`.replay` 파일을 `.rep`로 저장합니다. 받은 매치(`match_id`)는 SQLite(`data/state.db`)에 기록되어
다시 실행해도 중복 다운로드하지 않습니다. 임시 `.part` 파일로 받은 뒤 완료 시 교체하며,
API가 준 MD5가 있으면 검증합니다. (여러 플레이어/주기 실행은 Step 4의 `watch`를 사용하세요.)

```
python -m scr_collector download --toon <닉네임>
python -m scr_collector download --toon <닉네임> --gateway 30 --limit 10 --out ./replays --db ./data/state.db --port 50123 --timeout 30
```

파일은 `<out>/<닉네임>/{YYYYMMDD_HHMMSS(UTC)}_{매치업}_{결과}_{맵}_{매치ID 앞 8자}.rep` 형태로 저장됩니다.

- `매치업`: 1대1이고 추적 대상이 `players`에 있으면 `추적대상(P)_vs_상대(T)` (종족을 모르면 `(P)` 생략). 그 외에는 `닉네임`만 사용합니다.
- `결과`: 승리 `W`, 패배 `L`. 알 수 없거나 무승부면 생략합니다. `맵`이 비어 있으면 역시 생략합니다.
- 시간 정보가 없거나 API의 미설정 값(`0xFFFFFFFF` = `4294967295`)이면 `unknown`으로 표시하며, 새 매치는 playerinfo에서 시간을 보충합니다.
- Windows 금지 문자는 `_`로 바뀌고, 전체 파일명은 180자 이하입니다 (`.rep`와 매치ID 접미사는 유지).

```
저장: replays\oooweiwei\20260528_202640_oooweiwei(Z)_vs_PlutoV2.0(Z)_W_Backrooms 1.1_44DC52CE.rep
완료: 다운로드 1건, 중복 건너뜀 2건, 실패 0건
```

다운로드가 하나라도 실패하면 나머지는 계속 시도한 뒤 종료 코드 1로 끝납니다 (실패한 매치는 DB에 기록되지 않아 다음 실행에서 재시도).

다른 플레이어 계정처럼 프로필에 리플레이 `url`이 비어 있으면, 새 매치에 한해 `/web-api/v1/matchmaker-gameinfo-playerinfo/{match_id}`로 URL/MD5를 보충합니다 (`matches`, `download`, `watch` 공통).
`replays/`와 `data/`는 `.gitignore`에 포함되어 있습니다.

## Step 4: 여러 플레이어 주기 추적 (`watch`)

`targets.example.json`을 `targets.json`으로 복사해 추적할 플레이어를 적습니다.
(`targets.json`은 `.gitignore`에 포함되어 커밋되지 않습니다.)

```
copy targets.example.json targets.json
```

```json
{
  "targets": [
    {"toon": "PlutoV2.0", "gateway": 30, "limit": 10},
    {"toon": "PurpleWaAIIDE26"}
  ]
}
```

- `toon`은 필수(비어 있으면 안 됨), `gateway`(기본 30)와 `limit`(기본 10)은 1 이상의 정수이며 생략하면 기본값을 씁니다.
- 잘못된 항목/중복 항목은 경고를 출력하고 건너뜁니다. 파일이 없거나, JSON이 올바르지 않거나, 유효한 대상이 하나도 없으면 한국어 오류와 함께 종료 코드 1로 끝납니다.

```
python -m scr_collector watch                      # targets.json을 300초마다 반복 (Ctrl+C로 종료)
python -m scr_collector watch --once               # 한 라운드만 실행하고 종료
python -m scr_collector watch --config targets.json --interval 300 --delay 1.0 --out ./replays --db ./data/state.db --port 50123 --timeout 30
```

각 라운드는 대상 플레이어마다 `download`와 같은 로직(같은 저장 폴더/SQLite 중복 방지)으로 새 리플레이만 받고,
대상 사이에 `--delay`초(기본 1.0) 쉽니다. 한 대상이 실패해도(404, 시간 초과 등) stderr에 기록하고 나머지를 계속 처리합니다.
라운드가 끝나면 요약을 출력합니다.

```
[21:05:12] 라운드 완료: 대상 2명, 신규 다운로드 3건, 중복 17건, 실패 0건
```

- `--once`: 모든 대상을 한 번 처리하고, 실패(대상 조회 실패 또는 다운로드 실패)가 없으면 종료 코드 0, 하나라도 있으면 1.
- 반복 모드: `--port`를 지정하지 않았다면 StarCraft.exe가 아직 실행 중이 아니거나 재시작되어 포트가 바뀌어도
  한국어 경고를 출력하고 다음 주기에 포트를 다시 찾습니다(종료하지 않음). Ctrl+C를 누르면 `추적을 종료합니다.`를 출력하고 종료 코드 0으로 끝납니다.
- `--interval`은 0보다 커야 하고 `--delay`는 0 이상이어야 합니다.

## 짧은 경기 건너뛰기 (`--min-duration`)

`download`와 `watch`에 `--min-duration <초>`를 주면, 받은 `.rep` 헤더의 프레임 수(`frames * 0.042`초)로
경기 길이를 계산해 그보다 짧은 경기는 파일을 삭제하고 SQLite에만 기록합니다(다음 실행에서 다시 받지 않음).
기본값 0은 사용 안 함이며, 0 이상이어야 합니다. 헤더를 읽을 수 없는 `.rep`(구형 PKWare 포맷, 손상 등)는 그대로 보관합니다.
`run.bat`은 `--min-duration 180`(3분 미만 제외)으로 실행합니다.

```
python -m scr_collector download --toon <닉네임> --min-duration 180
python -m scr_collector watch --once --min-duration 180
```

```
건너뜀(짧은 경기 1분 24초): 매치 MM-44DC52CE-EE40-11F1-8309-FA167BDDA520
완료: 다운로드 2건, 중복 건너뜀 0건, 실패 0건, 짧은 경기 건너뜀 1건
```

## 테스트

StarCraft.exe 없이 실행됩니다 (subprocess/urllib 모킹).

```
python -m unittest discover -s tests -v
```
