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

`--toon`에 닉네임을 지정하면 최근 1v1 래더 매치(기본 5건)를 조회하고 매치별 리플레이 다운로드 URL을 추출합니다.
(`.rep` 파일 다운로드/저장은 하지 않습니다.)

```
python -m scr_collector matches --toon <닉네임>                       # 기본: gateway 30(Korea), 최근 5건
python -m scr_collector matches --toon <닉네임> --gateway 30 --limit 10 --port 50123
python -m scr_collector matches --toon <닉네임> --raw                 # 원본 JSON 출력 (실제 스키마 확인용)
```

출력 예:

```
최근 매치 2건 (toon=Player, gateway=30)
매치 111 | 맵=Fighting Spirit | 시각=2026-01-02T03:04:05Z | 결과=win | 리플레이: https://example.com/replays/abc123.rep
매치 222 | 맵=Circuit Breaker | (리플레이 URL 없음)
```

- 플레이어를 찾지 못하거나 요청에 실패하면 한국어 오류를 stderr로 출력하고 종료 코드 1로 끝납니다.
- 실제 응답 스키마는 아직 검증되지 않아 파서는 관대하게 동작합니다. 필드가 비어 보이면 `--raw`로 원본을 확인하세요
  (매치 목록 응답과 첫 매치의 상세 응답을 출력).

## 테스트

StarCraft.exe 없이 실행됩니다 (subprocess/urllib 모킹).

```
python -m unittest discover -s tests -v
```
