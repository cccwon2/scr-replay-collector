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

## 테스트

StarCraft.exe 없이 실행됩니다 (subprocess/urllib 모킹).

```
python -m unittest discover -s tests -v
```
