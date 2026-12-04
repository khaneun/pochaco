# pochaco — Claude Code 가이드

빗썸 기반 AI 자동매매 시스템. Python 3.10+, 단일 진입점(`main.py`), 의존성 주입 구조.

---

## 프로젝트 구조

```
main.py                  # 진입점 — 6개 Agent 조립 및 스레드 조율
config/settings.py       # Pydantic-settings 싱글톤 (AWS Secrets Manager 연동)
core/
  bithumb_client.py      # 빗썸 REST/WebSocket API (JWT HS256 v2 인증)
  llm_provider.py        # LLM 추상화 (Anthropic/OpenAI/Gemini 교체 가능)
  telegram_bot.py        # 텔레그램 알림 + 명령어 봇
  websocket_client.py    # 실시간 시세 WebSocket
strategy/
  agents/                # 6개 전문가 Agent
    base_agent.py        # BaseSpecialistAgent 추상 기반 (LLM 호출, 피드백 관리)
    market_analyst.py    # 시장 분석가 (시장 흐름·리스크·투자 적합성 판단)
    asset_manager.py     # 자산 운용가 (투자 비율 동적 결정 30~95%)
    buy_strategist.py    # 매수 전문가 (코인 선정·TP/SL 결정)
    sell_strategist.py   # 매도 전문가 (보유 중 TP/SL 동적 조정)
    portfolio_evaluator.py # 포트폴리오 평가가 (매매 성과 분석·파라미터 제안)
    meta_evaluator.py    # 총괄 평가가 (3시간 주기 전문가 평가·점수화·피드백)
  agent_coordinator.py   # AgentCoordinator — 6개 Agent 오케스트레이션
  trend_follower.py      # v6 일봉 추세추종 (STRATEGY_MODE=trend, 현 운영 모드)
  ai_agent.py            # 데이터 클래스 (AgentDecision, TradeEvaluation) + 레거시 TradingAgent
  trading_engine.py      # 핵심 매매 루프 + 스마트 매도 상태 머신
  strategy_optimizer.py  # 매매 직후 다음 TP/SL 최적화
  coin_selector.py       # 변동성·모멘텀·거래량 수학적 사전 필터링
  market_analyzer.py     # 시장 데이터 수집/가공
  position_manager.py    # 포지션 감시 및 익절/손절 실행
  cooldown.py            # 재매수 쿨다운 (thread-safe 레지스트리)
database/
  models.py              # SQLAlchemy ORM (Trade, Position, DailyReport, StrategyEvaluation, AgentScore, AgentDecisionLog)
  repository.py          # Thread-safe CRUD (전문가 점수·의사결정 로그 포함)
  backup.py              # SQLite 자동 백업
scheduler/jobs.py        # APScheduler (리포트, 백업, 3시간 총괄 평가)
dashboard/
  terminal_ui.py         # Rich 터미널 실시간 대시보드
  web_server.py          # HTTP 웹 대시보드 (종합 + 전문가 실적표 2페이지)
                         # API: /api/status, /api/experts, /api/liquidate
                         #      /api/agent/prompt, /api/agent/chat, /api/agent/update_prompt
ops/sweep_dust.py        # 최소주문 미만 잔여 코인 일회성 정리 (보충매수→전량매도)
ops/disk_guard.py        # 디스크 가드 — 보관기간·용량 버퍼 정리 (<app>-diskguard.timer 매시)
deploy/
  deploy.sh              # EC2 rsync 배포 스크립트 (venv 재생성 포함)
  systemd/               # drop-in (봇 OOM 보호·수집기/백테스트 메모리 상한·journald 상한)
  setup_ec2.sh           # EC2 초기 설정
  pochaco.service        # systemd 유닛 파일
```

---

## 코딩 스타일

### 명명 규칙
| 범주 | 스타일 | 예시 |
|------|--------|------|
| 함수/변수/메서드 | `snake_case` | `get_krw_balance()`, `daily_start_krw` |
| 클래스/예외/Enum | `PascalCase` | `TradingEngine`, `AgentDecision`, `_ExitPhase` |
| 모듈 레벨 상수 | `_UPPER_SNAKE` (private) | `_MIN_VOLUME_KRW`, `_ADJUST_INTERVAL_SEC` |
| Private 멤버 | `_` 접두사 | `_jwt_header()`, `_price_fail_count` |

### 주석/문서
- **한국어** 사용 (주석, docstring, 로그 메시지 모두)
- 섹션 구분: `# ────────────────────────────────────────── (80자)`
- 소섹션: `# ── 소제목`
- Docstring: Args/Returns 명시

```python
def example(param: str) -> str | None:
    """짧은 요약.

    상세 설명:
      - 항목 1
      - 항목 2

    Args:
        param: 설명

    Returns:
        반환값 설명
    """
```

### 타입 힌팅
Python 3.10+ 문법 사용:
```python
def foo(x: str | None = None) -> tuple[list[str], dict]:
    ...
```

### 에러 핸들링
```python
# 부분 실패 허용 — 폴백값 설정
try:
    data = client.get_data()
except Exception:
    data = []  # 폴백, 매매 로직은 계속

# 연쇄 에러 방지 — 알림 실패가 매매 중단 유발 금지
try:
    notifier.send(msg)
except Exception as e:
    logger.warning(f"알림 발송 실패: {e}")
```

### 로깅
```python
logger = logging.getLogger(__name__)

logger.info("=== 모듈명 시작 ===")
logger.debug("[기능명] 상세값: {변수}")
logger.warning("[경고 상황] 이유")
logger.error(f"[오류 설명] {e}", exc_info=True)
```

메시지 형식: `[모듈/기능] 설명: 값`

---

## 핵심 패턴

### 1. 6개 전문가 Agent 시스템
```python
# strategy/agents/ — BaseSpecialistAgent를 상속하는 6개 전문가
# strategy/agent_coordinator.py — 오케스트레이터
# 매매 파이프라인: MarketAnalyst → AssetManager → BuyStrategist → (보유) → SellStrategist → PortfolioEvaluator
# 3시간 주기: MetaEvaluator가 5개 전문가 평가 → feedback_prompt 동적 주입

coordinator.select_coin(snapshots, eval_stats, coin_scores)   # 시장분석→배분→코인선정
coordinator.should_adjust_strategy(...)                        # 매도 전문가 조정
coordinator.evaluate_trade(...)                                # 포트폴리오 평가
coordinator.run_meta_evaluation()                              # 총괄 평가 (스케줄러)

# 대시보드 연동
coordinator.get_agent_prompt(role)                  # base_prompt + feedback_prompt 반환
coordinator.chat_with_agent(role, message, history) # 멀티턴 대화 (history: list[dict])
coordinator.update_agent_prompt(role, new_prompt)   # base_prompt 즉시 업데이트
```

### 2. 의존성 주입 (main.py에서 조립)
모든 컴포넌트는 `main.py`에서 생성 후 생성자로 주입. 6개 Agent → AgentCoordinator → TradingEngine.

### 3. Thread-safe DB 세션
```python
@contextmanager
def _session(self) -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

# 사용
with self._session() as db:
    db.add(record)
```

### 4. 데이터 클래스
전달용 값 객체는 `@dataclass`:
```python
@dataclass
class AgentDecision:
    symbol: str
    take_profit_pct: float
    stop_loss_1st_pct: float
    stop_loss_pct: float
    confidence: float
    reason: str
    llm_provider: str = ""
```

### 5. 추상화 레이어 (LLM 교체)
```python
class BaseLLMProvider(ABC):
    @abstractmethod
    def chat(self, prompt: str, max_tokens: int = 1024) -> str: ...

    @abstractmethod
    def chat_with_system(self, system: str, messages: list[dict], max_tokens: int = 1024) -> str: ...
    # messages 형식: [{"role": "user", "content": "..."}, {"role": "assistant", "content": "..."}]
    # Anthropic: system= 파라미터 + messages 배열
    # OpenAI: system role 메시지 prepend
    # Gemini: 시스템 지침 + 대화 이력 단일 텍스트 구성

    @property
    @abstractmethod
    def provider_name(self) -> str: ...
```
`.env`의 `LLM_PROVIDER=anthropic|openai|gemini`로 전환.

### 6. 상태 머신 (매도 로직)
```python
class _ExitPhase(Enum):
    MONITORING = "monitoring"    # 일반 감시 (손절 포함)
    TRAILING_TP = "trailing_tp"  # 익절 진입 후 트레일링
```

### 7. 쿨다운 레지스트리
```python
# strategy/cooldown.py — 모듈 레벨 싱글톤
_cooldowns: dict[str, float] = {}
_lock = threading.Lock()

register_cooldown(symbol, minutes)  # 재매수 금지
is_on_cooldown(symbol) -> bool
```

---

## 운영 전략 — v6.0 일봉 추세추종 (trend_follower.py)

| 항목 | 값 |
|------|----|
| 모드 | `STRATEGY_MODE=trend` (legacy = 아래 5분봉 엔진) |
| 대상 | `TREND_SYMBOLS` BTC,ETH 동일 비중 |
| 신호 | 업비트 공개 일봉, 전일 종가 > SMA(`TREND_SMA_DAYS`=50) → 보유 / 아니면 전량 매도 |
| 실행 | 매일 09:05 KST + 기동 직후 1회 (실잔고 기준 멱등) |
| 미가동 | trend 모드에선 5분봉 엔진 스레드·3시간 MetaEvaluator 미가동 |
| 근거 | `backtest/trend_daily.py` — OOS(2022~) CAGR +34% / MDD -31% |

약세장(신호 off)에는 현금 대기가 정상 동작. 파라미터 변경은 `backtest.trend_daily`로 OOS 확인 후에만.

## (legacy) 매매 전략 핵심 수치 (trading_engine.py) — v4.4

| 파라미터 | 범위 |
|---------|------|
| 1차 분할 익절 | +1.0% (50% 매도) |
| 2차 분할 익절 | +2.5% (30% 매도) |
| 최종 손절 | -1.5% 단일 손절 (분할 손절 폐지) |
| 익절 진입 (TP) | optimizer 결정 (3.0~4.5%) 도달 시 트레일링 |
| 트레일링 타임아웃 | 30분 |
| AI 동적 조정 간격 | 30분 |
| **최대 보유 시간** | **6시간** (v4.4: 12h → 6h) |
| **3시간 무수익 조기청산** | peak < +1.0% 시 즉시 종료 |
| **신규 진입 최소 간격** | 60분 (v4.4) |
| **단일코인 진입금 상한** | 총자산 × `ENTRY_PER_COIN_PCT` (기본 8%, v5.1 설정화) |
| **포트폴리오 코인 수** | `ENTRY_PORTFOLIO_SIZE` (기본 5, 확신도 상위) |
| **1h RSI 진입 상한** | `ENTRY_RSI_MAX` (기본 75) |
| **드로다운 진입 정지** | `ENTRY_DRAWDOWN_STOP_PCT` (기본 0=off) |
| **투자비율 클램프** | 0.55 ~ 0.75 (v4.4) |

## 쿨다운/블랙리스트 (cooldown.py) — v4.4

| 유형 | 차단 기간 |
|------|----------|
| take_profit 후 동일 코인 | 6시간 (v4.4: 30분 → 6h) |
| stop_loss 후 동일 코인 | 12시간 |
| manual (수동 청산) | 60분 |
| 7일 손실 3회 이상 우세 | 5일 |
| 손실 2회 + 폭락(-2%↓) 1회 | 3일 |

## 거래소별 임계값 (coin_selector.py) — v4.4

| 거래소 | 최소 거래대금 |
|--------|--------------|
| bithumb | 300억원 |
| upbit | 100억원 |

---

## 설정 (config/settings.py)

```python
from config.settings import settings

settings.BITHUMB_API_KEY
settings.LLM_PROVIDER        # "anthropic" | "openai" | "gemini"
settings.HEADLESS            # True = EC2 서비스 모드 (터미널 UI 없음)
settings.POSITION_CHECK_INTERVAL  # 포지션 점검 주기(초)
settings.DASHBOARD_PORT      # 기본 8080
```

`.env` 파일 또는 AWS Secrets Manager(`AWS_SECRET_NAME` 환경변수)로 설정 주입.

---

## 커밋 메시지 규칙

```
feat: 기능 설명 (v버전)
fix: 버그 설명
docs: 문서 업데이트
style: 코드 스타일 변경 (로직 없음)
refactor: 리팩토링
```

- 한국어 사용
- 한 줄, 80자 이내
- 버전 변경 시 끝에 `(v2.4.0)` 표기

---

## 실행

```bash
python main.py                  # 기본 (터미널 UI)
HEADLESS=true python main.py    # 서비스 모드
```

---

## EC2 배포

```bash
# 권장: deploy.sh 사용 (venv 재생성 + 패키지 설치 + 서비스 재시작 자동화)
EC2_HOST=ec2-user@<IP> SSH_KEY=~/kitty-key.pem bash deploy/deploy.sh

# 수동 rsync 시 .venv/ 반드시 exclude
rsync -avz --delete \
  --exclude='.venv/' --exclude='.env' --exclude='*.db' \
  --exclude='__pycache__/' --exclude='*.pyc' \
  -e "ssh -i ~/kitty-key.pem" \
  ./ ec2-user@<IP>:/opt/pochaco/
```

**EC2 주의사항:**
- EC2 기본 Python은 3.9 — `.venv`는 반드시 `python3.12 -m venv .venv`로 생성
  (`dict | None` 등 3.10+ 타입 힌트가 코드 전반에 사용됨)
- 서비스: `sudo systemctl restart pochaco` / 로그: `sudo journalctl -u pochaco -f`
- `.venv` 없으면 deploy.sh가 자동 재생성, 직접 rsync 시 `--exclude='.venv/'` 누락하면 venv 삭제됨

---

## 작업 시 주의사항

- **테스트** — `tests/` (unittest): `.venv/bin/python -m unittest discover tests`
- **동시성** — DB 세션은 반드시 `_session()` context manager 사용; 공유 상태에는 `threading.Lock()` 적용
- **부분 실패 허용** — 코인 1개 조회 실패가 전체 사이클을 중단시키면 안 됨
- **알림 이중 장애 방지** — 텔레그램 발송 실패가 매매 로직 예외로 전파되지 않도록 분리
- **파라미터 범위 준수** — TP/SL 수정 시 optimizer의 clamp 범위(tp: 4~10%, sl1: -1.5% 고정, sl2: -1.7~-2.0%) 내에서 변경
- **KST 시간** — UI/로그 출력은 KST, DB 저장은 UTC
