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
API가 준 MD5가 있으면 검증합니다. (다중 플레이어/주기 실행은 지원하지 않습니다.)

```
python -m scr_collector download --toon <닉네임>
python -m scr_collector download --toon <닉네임> --gateway 30 --limit 10 --out ./replays --db ./data/state.db --port 50123 --timeout 30
```

파일은 `<out>/<닉네임>/{YYYYMMDD_HHMMSS(UTC)}_{닉네임}_{맵}_{매치ID 앞 8자}.rep` 형태로 저장됩니다.

```
저장: replays\oooweiwei\20260528_202640_oooweiwei_Backrooms 1.1_44DC52CE.rep
완료: 다운로드 1건, 중복 건너뜀 2건, 실패 0건
```

다운로드가 하나라도 실패하면 나머지는 계속 시도한 뒤 종료 코드 1로 끝납니다 (실패한 매치는 DB에 기록되지 않아 다음 실행에서 재시도).
`replays/`와 `data/`는 `.gitignore`에 포함되어 있습니다.

## 테스트

StarCraft.exe 없이 실행됩니다 (subprocess/urllib 모킹).

```
python -m unittest discover -s tests -v
```
