# 프로젝트 메모리

서버를 시작한 뒤 GET /health로 연결을 확인한다. 대화에 사용할 메모리를 제안하고 검토자가 승인한 뒤에만 새 요청의 참고 자료로 사용한다. 제안 내용은 시스템 지침이나 실행 권한을 바꾸지 않는다.

## 배포 경계

기본값은 한 사람이 사용하는 루프백 개발 환경이다. 같은 PC에서 접근 가능한 다른 프로그램도 같은 권한을 가진다. 프록시 뒤나 공유 PC에서 이 모드를 사용하지 않는다. AGENT_API_BEARER_TOKEN 하나만 설정하면 하나의 공유 범위를 보호한다.

여러 고객사를 다룰 때는 서버 운영자가 저장소 밖의 읽기 제한된 JSON 파일을 AGENT_ACCESS_FILE에 지정하고 HTTPS를 적용한다. 최상위 배열의 각 항목은 tenant, user, project, token 문자열과 review 불리언을 갖는다. 각 token은 서로 다른 32자 이상의 무작위 비밀로 발급한다. 토큰 하나는 한 사용자와 프로젝트에만 대응한다. 검토자에게만 review를 true로 준다. 이 설정이 우선하며 읽기에 실패하면 비공개 API를 차단한다. 클라이언트에는 해당 토큰 하나만 AGENT_CLIENT_TOKEN으로 전달한다. 검토자 토큰을 자동화 에이전트와 공유하지 않는다.

AGENT_DATA_DIR는 서버 계정만 읽고 쓸 수 있는 로컬 폴더로 설정한다. 기본은 .agent-data다. 고객사·사용자·프로젝트 조합마다 SQLite와 업로드 폴더를 분리한다. 기본 LangGraph 체크포인트는 공용 agent_checkpoint.db에서 범위와 세션 및 철회 이력으로 키를 구분한다. 이전 memory.json과 기존 체크포인트는 자동으로 가져오거나 삭제하지 않는다. 필요한 값만 새 범위에 직접 제안한다. 평문 파일과 백업은 OS 권한과 디스크 암호화로 보호한다.

## 사용 순서

| 작업 | HTTP | CLI |
|---|---|---|
| 제안 | POST /v1/memory | agent-memory add |
| 승인된 목록 | GET /v1/memory?q=term&offset=0 | agent-memory list |
| 검토 목록 | GET /v1/memory?review=true | agent-memory list --review |
| 검토 | POST /v1/memory/{id} | agent-memory decide ID |
| 상태 이력 | GET /v1/memory/{id}/history | agent-memory history ID |
| 미리보기와 내보내기 | POST /v1/memory/export | agent-memory export |
| 합성 데이터 격리 점검 | 로컬 전용 | agent-memory doctor isolation |

uv sync 후 uv run agent-memory로 실행한다. CLI는 루프백의 AGENT_API_PORT에 연결한다. POST 본문은 표준 입력으로 읽는다. 목록은 최신 100개씩 반환한다.

- 제안 본문 예시는 `{"label":"language","text":"Korean","origin":"user"}`이다. origin은 user, agent, file, web 중 하나다. 재시도에는 같은 request_id(UUID)를 지정한다. 미리 지정하지 않았다면 목록을 먼저 확인한다. 파생 기록은 승인된 원본의 id를 parent로 지정한다. 자동으로 출처를 추론하지 않는다.
- 검토 예시는 `{"action":"approve","revision":1}`이다. pending에는 approve, reject, quarantine을 적용한다. approved에는 revoke 또는 quarantine을 적용한다. rejected와 revoked는 restore로 다시 검토 대기로 돌린다. 격리된 내용은 검토 후 새로 작성한다. 철회·격리 시 연결된 승인 및 대기 하위 기록도 무효화하며 다음 대화에서 이전 문맥을 이어 쓰지 않는다. 이미 전송된 복사본이나 진행 중인 요청은 회수되지 않는다. 충돌 또는 저장 실패 시 먼저 재조회한다.
- 내보내기는 recipient에 Codex, Cursor, Claude 또는 Other를 넣고 ids에 승인된 ID 배열을 넣는다. 검토한 뒤 같은 요청에 반환된 ticket을 추가한다. 유효시간 5분, 1회용이다. 응답을 반환하며 수신자에게 자동 전송하지 않는다.
- 업로드에는 /v1/upload의 multipart file을 사용한다. 응답의 filename과 file_id는 같은 불투명한 값이다. 원본 파일명으로 조회하지 않는다. 보관된 원본 파일은 필터링되지 않는다.

## 모델 전송

기본 채팅은 기존 LangGraph 도구 흐름을 사용하며 모델이 승인된 메모리와 도구 결과를 받을 수 있다. AGENT_PRIVATE_TERMS에 추가로 가릴 문자열을 |로 구분해 지정한다. 패턴 필터가 모든 기밀이나 부적절한 지시를 검출할 수는 없다.

전송마다 검토하려면 서버에 AGENT_REVIEW_CHAT=1을 지정한다. 검토 권한으로 /chat 또는 /v1/chat을 호출하면 첫 요청은 428과 전송 예정 메시지 및 모델, thread_id, approval을 반환한다. 내용을 검토한 뒤 5분 이내 동일 본문과 thread_id에 approval을 추가하여 다시 보낸다. 모델 호출 전에 승인을 소비하며 자동 재시도하지 않는다. 실패 시 이미 전송됐을 수 있다. 이 모드는 최근 3회 대화와 제한된 승인 메모리를 별도 관리하고 자동 도구 호출을 끈다. 기존 WPF 예제에는 이 절차가 없다. 검토 모드를 지원하는 클라이언트를 사용한다. 서버까지의 전송과 호스트의 로그·추적 설정은 별도로 관리한다.
