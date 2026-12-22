import asyncio
import datetime
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from logging import getLogger
from typing import Any

import aiohttp
from dateutil.relativedelta import relativedelta

OPENAI_API_BASE_URL = "https://api.openai.com/v1"
JST = datetime.timezone(datetime.timedelta(hours=9))
UTC = datetime.UTC
HTTP_OK = 200
logger = getLogger(__name__)


class OpenAIUsageApiError(RuntimeError):
    """OpenAI Organization Usage APIから正常な応答を取得できなかったことを表します。"""


@dataclass
class ModelUsage:
    """モデル別のリクエスト数とトークン利用量。"""

    model: str
    requests: int = 0
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class OpenAIUsageSummary:
    """Discordへ表示する1日分のOpenAI利用量と確定コスト。"""

    report_date: datetime.date
    completion_usage: list[ModelUsage] = field(default_factory=list)
    embedding_usage: list[ModelUsage] = field(default_factory=list)
    costs: dict[str, Decimal] = field(default_factory=dict)
    currency: str = "usd"
    usage_available: bool = False
    image_requests: int = 0
    credit_period: tuple[datetime.date, datetime.date] | None = None
    credit_cost: Decimal | None = None

    @property
    def total_cost(self) -> Decimal:
        """費目別コストの合計を返します。"""
        return sum(self.costs.values(), start=Decimal())


def credit_period_for_date(
    report_date: datetime.date,
    first_period: tuple[datetime.date, datetime.date] | None,
) -> tuple[datetime.date, datetime.date] | None:
    """対象日を含む特典期間をUTC日付の半開区間で返す。初回は途中付与に対応する。"""
    if first_period is None or report_date < first_period[0]:
        return None
    _, renewal = first_period
    if report_date < renewal:
        return first_period
    # 月末に丸めた後も次月は本来の更新日に戻す。
    start = report_date + relativedelta(day=renewal.day)
    if start > report_date:
        start = report_date + relativedelta(months=-1, day=renewal.day)
    return start, start + relativedelta(months=1, day=renewal.day)


class OpenAIOrganizationUsageClient:
    """Organization Usage APIとCosts APIから日次集計を取得します。"""

    def __init__(
        self,
        admin_api_key: str,
        *,
        project_id: str | None = None,
        credit_first_period: tuple[datetime.date, datetime.date] | None = None,
    ) -> None:
        self._credit_first_period = credit_first_period
        self._admin_api_key = admin_api_key
        self._project_id = project_id

    def _parameters(self, start: datetime.datetime, end: datetime.datetime) -> list[tuple[str, str]]:
        """日次と期間累計で同じプロジェクトとUTC境界を使用します。"""
        base_parameters = [
            ("start_time", str(int(start.timestamp()))),
            ("end_time", str(int(end.timestamp()))),
            ("bucket_width", "1d"),
            ("limit", str((end - start).days)),
        ]
        if self._project_id is not None:
            base_parameters.append(("project_ids", self._project_id))

        return base_parameters

    async def fetch_daily_summary(self, report_date: datetime.date) -> OpenAIUsageSummary:
        """指定したUTC暦日の利用量と請求コストを取得します。"""
        start, end = utc_report_period(report_date)
        base_parameters = self._parameters(start, end)
        period = credit_period_for_date(report_date, self._credit_first_period)
        headers = {"Authorization": f"Bearer {self._admin_api_key}"}
        async with aiohttp.ClientSession(headers=headers) as session:
            cost_results = await self._fetch_all_results(
                session,
                "/organization/costs",
                [*base_parameters, ("group_by", "line_item")],
            )
            costs, currency = _aggregate_costs(cost_results)
            credit_cost = None
            if period is not None:
                # 対象日分は取得済みの日次額を使い、前日までの費用だけを加算する。
                credit_cost = sum(costs.values(), start=Decimal())
                if period[0] < report_date:
                    period_start, _ = utc_report_period(period[0])
                    try:
                        previous = await self._fetch_all_results(
                            session, "/organization/costs", self._parameters(period_start, start)
                        )
                        previous_costs, _ = _aggregate_costs(previous)
                        credit_cost += sum(previous_costs.values(), start=Decimal())
                    except Exception:
                        logger.exception("Failed to fetch credit period costs (report_date=%s)", report_date)
                        credit_cost = None
            completion_results, embedding_results, image_results, usage_available = await self._fetch_usage_results(
                session,
                base_parameters,
            )

        completion_usage = _aggregate_model_usage(completion_results)
        image_requests = {usage.model: usage.requests for usage in _aggregate_model_usage(image_results)}
        for usage in completion_usage:
            if usage.model.startswith(("gpt-image-", "chatgpt-image-")):
                # 同じモデルが両方のエンドポイントに現れても二重計上しない。
                image_requests[usage.model] = max(image_requests.get(usage.model, 0), usage.requests)
        completion_usage = [usage for usage in completion_usage if not usage.model.startswith(("gpt-image-", "chatgpt-image-"))]
        return OpenAIUsageSummary(
            report_date=report_date,
            completion_usage=completion_usage,
            embedding_usage=_aggregate_model_usage(embedding_results),
            costs=costs,
            credit_period=period,
            credit_cost=credit_cost,
            currency=currency,
            usage_available=usage_available,
            image_requests=sum(image_requests.values()),
        )

    async def _fetch_usage_results(
        self,
        session: aiohttp.ClientSession,
        base_parameters: list[tuple[str, str]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], bool]:
        """Usage API障害を確定コスト取得から分離する。"""
        try:
            completion_results, embedding_results, image_results = await asyncio.gather(
                self._fetch_all_results(
                    session,
                    "/organization/usage/completions",
                    [*base_parameters, ("group_by", "model")],
                ),
                self._fetch_all_results(
                    session,
                    "/organization/usage/embeddings",
                    [*base_parameters, ("group_by", "model")],
                ),
                self._fetch_all_results(
                    session,
                    "/organization/usage/images",
                    [*base_parameters, ("group_by", "model")],
                ),
            )
        except Exception:
            logger.exception("Failed to fetch OpenAI organization usage details")
            return [], [], [], False
        return completion_results, embedding_results, image_results, True

    async def _fetch_all_results(
        self,
        session: aiohttp.ClientSession,
        path: str,
        parameters: list[tuple[str, str]],
    ) -> list[dict[str, Any]]:
        """カーソルを辿り、全バケット内の結果を平坦化して返します。"""
        results: list[dict[str, Any]] = []
        page: str | None = None
        while True:
            request_parameters = [*parameters]
            if page is not None:
                request_parameters.append(("page", page))
            async with session.get(f"{OPENAI_API_BASE_URL}{path}", params=request_parameters) as response:
                if response.status != HTTP_OK:
                    body = await response.text()
                    message = f"OpenAI Usage API returned HTTP {response.status}: {body[:500]}"
                    raise OpenAIUsageApiError(message)
                payload = await response.json()

            for bucket in payload.get("data", []):
                results.extend(bucket.get("results", []))
            if not payload.get("has_more"):
                return results
            page = payload.get("next_page")
            if not isinstance(page, str) or not page:
                message = "OpenAI Usage API indicated another page without a cursor"
                raise OpenAIUsageApiError(message)


def _aggregate_model_usage(results: list[dict[str, Any]]) -> list[ModelUsage]:
    """API結果をモデル単位に集約します。"""
    usages: dict[str, ModelUsage] = {}
    for result in results:
        model = str(result.get("model") or "不明なモデル")
        usage = usages.setdefault(model, ModelUsage(model=model))
        usage.requests += int(result.get("num_model_requests") or 0)
        usage.input_tokens += int(result.get("input_tokens") or 0)
        usage.cached_input_tokens += int(result.get("input_cached_tokens") or 0)
        usage.output_tokens += int(result.get("output_tokens") or 0)
    return sorted(usages.values(), key=lambda usage: usage.requests, reverse=True)


def utc_report_period(report_date: datetime.date) -> tuple[datetime.datetime, datetime.datetime]:
    """Costs APIと一致するUTC日次期間の開始・終了を返す。"""
    start = datetime.datetime.combine(report_date, datetime.time.min, tzinfo=UTC)
    return start, start + datetime.timedelta(days=1)


def _aggregate_costs(results: list[dict[str, Any]]) -> tuple[dict[str, Decimal], str]:
    """API結果を費目単位に集約し、通貨コードとともに返します。"""
    costs: defaultdict[str, Decimal] = defaultdict(Decimal)
    currency = "usd"
    for result in results:
        line_item = str(result.get("line_item") or "その他")
        amount = result.get("amount") or {}
        costs[line_item] += Decimal(str(amount.get("value") or 0))
        currency = str(amount.get("currency") or currency)
    return dict(costs), currency
