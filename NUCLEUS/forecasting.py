"""forecasting.py — forecasting engine for NUCLEUS.

Multiple methods behind one `forecast()` interface returning a uniform
`ForecastResult`:

  * SMA / Exponential Smoothing — smoothed level + damped drift
  * Linear Regression            — trend regression with changepoints
  * Holt-Winters                 — damped local trend + seasonal cycle
  * SARIMAX / ARIMA              — ARMA + seasonal differencing
  * Prophet                      — explicit daily/weekly/yearly seasonality
  * Gradient Boosting (lags)     — ML on lag/rolling features (XGBoost/LightGBM
                                   when available, else sklearn)
  * Auto (Best Fit)              — backtests the above and keeps the lowest MAPE

Every method takes the same ``ForecastParams`` (Seasonality, Changepoint
Scale, Changepoint Range):

  ===================  ======================  ===================  =========================
  Method               Seasonality (auto)      Changepoint Scale    Changepoint Range
  ===================  ======================  ===================  =========================
  Prophet              native (mult./add.)     changepoint_prior    changepoint_range
  Linear Regression    Fourier terms (none)    trend flexibility    where changes may occur
  Holt-Winters         seasonal comp. (mult.)  trend layer + cap    trend layer
                                               on trend smoothing
  SARIMAX / ARIMA      seasonal order (add.)   trend layer          trend layer
  Gradient Boosting    seasonal lag (add.)     trend layer          trend layer
  SMA / Exp. Smoothing Fourier removal (none)  smoothing rate       minimum drift window
  ===================  ======================  ===================  =========================

The "trend layer" is a shared piecewise-linear trend with changepoints
(``_Trend``); those models forecast what the trend leaves and the trend is
added back. Multiplicative seasonality runs in log space for the models that
have no native multiplicative mode. Optional dependencies (prophet, xgboost,
lightgbm, statsmodels) are imported lazily and the engine degrades gracefully
when they are missing.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np
import pandas as pd

MIN_HISTORY_POINTS = 5
_BAND_K = 1.96  # ~95% interval multiplier for residual-based bands

AUTO_METHOD = "Auto (Best Fit)"


@dataclass
class ForecastResult:
    history: pd.Series
    forecast: pd.Series
    lower: pd.Series
    upper: pd.Series
    method: str
    notes: str = ""
    meta: dict = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Capability checks
# --------------------------------------------------------------------------- #
def _has(pkg: str) -> bool:
    try:
        __import__(pkg)
        return True
    except Exception:  # noqa: BLE001
        return False


def _prophet_available() -> bool:
    return _has("prophet")


def _statsmodels_available() -> bool:
    return _has("statsmodels")


def _boosting_backend() -> Optional[str]:
    """Return the best available gradient-boosting backend, or None."""
    if _has("xgboost"):
        return "xgboost"
    if _has("lightgbm"):
        return "lightgbm"
    if _has("sklearn"):
        return "sklearn"
    return None


def available_methods() -> list[str]:
    """Return selectable method names, best/most-capable first."""
    methods = [AUTO_METHOD, "SMA / Exponential Smoothing", "Linear Regression"]
    if _statsmodels_available():
        methods.append("Holt-Winters")
        methods.append("SARIMAX / ARIMA")
    if _boosting_backend() is not None:
        methods.append("Gradient Boosting (lags)")
    # Prophet is always offered; it falls back transparently if not installed.
    methods.append("Prophet")
    return methods


# --------------------------------------------------------------------------- #
# Forecast settings shared by every method
# --------------------------------------------------------------------------- #
SEASONALITY_MODES = ("auto", "none", "additive", "multiplicative")
CP_SCALE_MIN, CP_SCALE_MAX, CP_SCALE_DEFAULT = 0.001, 0.5, 0.05
CP_RANGE_MIN, CP_RANGE_MAX, CP_RANGE_DEFAULT = 0.5, 0.95, 0.8
_N_CHANGEPOINTS = 25
_FOURIER_ORDER = 3


@dataclass(frozen=True)
class ForecastParams:
    """Seasonality, Changepoint Scale and Changepoint Range, for all methods.

    * ``seasonality`` — ``auto`` (each model's own default), ``none``,
      ``additive`` or ``multiplicative``. The period follows the granularity
      (7 for daily, 24 for hourly, 52 weekly, 12 monthly) and is only used when
      the history covers at least two full cycles.
    * ``changepoint_scale`` — how freely the trend may change direction
      (Prophet's ``changepoint_prior_scale``; 0.001 = stiff, 0.5 = very
      flexible).
    * ``changepoint_range`` — share of the history in which trend changes may
      be placed (0.8 = the first 80%); the latest trend is therefore estimated
      over at least the final 20%.

    How each method applies them is described in ``_forecast_*`` and the
    module docstring. Values outside the allowed range are clipped.
    """
    seasonality: str = "auto"
    changepoint_scale: float = CP_SCALE_DEFAULT
    changepoint_range: float = CP_RANGE_DEFAULT

    def __post_init__(self):
        mode = str(self.seasonality).lower()
        if mode not in SEASONALITY_MODES:
            raise ValueError(f"Unknown seasonality mode: {self.seasonality!r}")
        object.__setattr__(self, "seasonality", mode)
        object.__setattr__(self, "changepoint_scale", float(np.clip(
            self.changepoint_scale, CP_SCALE_MIN, CP_SCALE_MAX)))
        object.__setattr__(self, "changepoint_range", float(np.clip(
            self.changepoint_range, CP_RANGE_MIN, CP_RANGE_MAX)))

    @property
    def flexibility(self) -> float:
        """Changepoint scale relative to its default (1.0 at the default)."""
        return self.changepoint_scale / CP_SCALE_DEFAULT

    @property
    def is_default(self) -> bool:
        return self == DEFAULT_PARAMS

    def as_dict(self) -> dict:
        return {"seasonality": self.seasonality,
                "changepoint_scale": self.changepoint_scale,
                "changepoint_range": self.changepoint_range}


DEFAULT_PARAMS = ForecastParams()


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #
def _future_index(series: pd.Series, horizon: int, freq: str) -> pd.DatetimeIndex:
    last = series.index[-1]
    return pd.date_range(start=last, periods=horizon + 1, freq=freq)[1:]


def _seasonal_period(freq: str, n: int) -> Optional[int]:
    """A sensible seasonal period for the given frequency, if data supports it."""
    base = {"min": 60, "h": 24, "D": 7, "W": 52, "MS": 12}.get(freq, 7)
    # Need at least two full cycles to estimate seasonality.
    return base if n >= 2 * base else None


def _residual_band(forecast: pd.Series, resid_std: float,
                   history_len: int) -> tuple[pd.Series, pd.Series]:
    """Build a widening band from residual std when a model gives no interval."""
    steps = np.arange(1, len(forecast) + 1)
    widen = resid_std * np.sqrt(1.0 + steps / max(history_len, 1))
    lower = forecast - _BAND_K * widen
    upper = forecast + _BAND_K * widen
    lower.name, upper.name = "lower", "upper"
    return lower, upper


def _clip_nonneg(result: ForecastResult, series: pd.Series) -> ForecastResult:
    """Keep bands sane and floor at zero when the history is non-negative."""
    if (series >= 0).all():
        result.forecast = result.forecast.clip(lower=0)
        result.lower = result.lower.clip(lower=0)
    result.upper = pd.concat([result.lower, result.upper], axis=1).max(axis=1)
    return result


def _season_plan(series: pd.Series, freq: str, params: ForecastParams,
                 auto: Optional[str]) -> tuple:
    """(mode, period, note) for one model.

    ``auto`` is the model's own default mode (None = no seasonality). A
    multiplicative request on data with zeros or negatives falls back to
    additive, and seasonality is dropped when the history is too short.
    """
    mode = auto if params.seasonality == "auto" else params.seasonality
    if mode in (None, "none"):
        return None, None, ""
    period = _seasonal_period(freq, len(series))
    if period is None:
        note = ("" if params.seasonality == "auto" else
                "Seasonality skipped: the history is shorter than two seasonal cycles.")
        return None, None, note
    if mode == "multiplicative" and not (series > 0).all():
        return ("additive", period,
                "Multiplicative seasonality needs positive values; used additive.")
    return mode, period, ""


def _fourier(t_steps: np.ndarray, period: int, order: int = _FOURIER_ORDER) -> np.ndarray:
    """Sine/cosine columns for a seasonal cycle of ``period`` steps."""
    cols = []
    for k in range(1, order + 1):
        angle = 2.0 * np.pi * k * t_steps / period
        cols += [np.sin(angle), np.cos(angle)]
    return np.column_stack(cols)


class _Trend:
    """Piecewise-linear trend with changepoints (the shared trend layer).

    Candidate changepoints are spread over the first ``changepoint_range`` of
    the history; their slope changes get a ridge penalty that loosens as
    ``changepoint_scale`` grows, so a small scale gives a near-straight line
    and a large one follows every bend. The forecast continues the final
    slope. Optional Fourier terms add a seasonal cycle in the same fit.
    """

    def __init__(self, y: np.ndarray, params: ForecastParams,
                 period: Optional[int] = None):
        n = len(y)
        self.n = n
        self.period = period
        # Prophet-style scaling: values by their largest magnitude, time to
        # [0, 1], so the scale means the same thing for any unit.
        self.mu = 0.0
        self.sd = float(np.max(np.abs(y))) or 1.0
        z = y / self.sd
        k = min(_N_CHANGEPOINTS, max(0, int(n * params.changepoint_range) - 2))
        self.cps = (np.linspace(0, params.changepoint_range, k + 2)[1:-1]
                    if k > 0 else np.array([]))
        X = self._design(np.arange(n))
        # Noise from adjacent differences: a bend in the trend is not noise.
        diffs = np.diff(z)
        sigma2 = max(float(np.var(diffs)) / 2.0 if len(diffs) > 1 else 0.0, 1e-8)
        lam = sigma2 / (params.changepoint_scale ** 2)
        penalty = np.zeros(X.shape[1])
        penalty[2:2 + len(self.cps)] = lam
        self.coef = np.linalg.solve(X.T @ X + np.diag(penalty) + 1e-9 * np.eye(X.shape[1]),
                                    X.T @ z)
        self.fitted = self.predict(np.arange(n))

    def _design(self, steps: np.ndarray) -> np.ndarray:
        t = steps / max(self.n - 1, 1)
        cols = [np.ones_like(t), t] + [np.maximum(0.0, t - s) for s in self.cps]
        X = np.column_stack(cols)
        if self.period:
            X = np.column_stack([X, _fourier(steps.astype(float), self.period)])
        return X

    def predict(self, steps: np.ndarray, seasonal: bool = True) -> np.ndarray:
        X = self._design(np.asarray(steps, dtype=float))
        coef = self.coef if seasonal or not self.period else \
            np.concatenate([self.coef[:2 + len(self.cps)],
                            np.zeros(len(self.coef) - 2 - len(self.cps))])
        return X @ coef * self.sd + self.mu


def _log_space(mode: Optional[str]) -> bool:
    return mode == "multiplicative"


# --------------------------------------------------------------------------- #
# Method implementations
# --------------------------------------------------------------------------- #
def _forecast_sma(series, horizon, freq, params=DEFAULT_PARAMS) -> ForecastResult:
    """Exponential smoothing with a damped drift.

    Changepoint Scale sets the smoothing rate (higher = adapts faster);
    Changepoint Range sets the drift window to at least the final
    (1 - range) of the history; Seasonality removes a Fourier seasonal cycle
    before smoothing and adds it back to the forecast (auto: none).
    """
    idx = _future_index(series, horizon, freq)
    mode, period, note = _season_plan(series, freq, params, None)
    y = series.to_numpy(dtype=float)
    work = np.log(y) if _log_space(mode) else y.copy()
    seasonal_hist = np.zeros(len(y))
    seasonal_future = np.zeros(horizon)
    if mode:
        steps = np.arange(len(y), dtype=float)
        detr = work - pd.Series(work).rolling(period, center=True,
                                              min_periods=1).mean().to_numpy()
        F = _fourier(steps, period)
        beta, *_ = np.linalg.lstsq(F, detr, rcond=None)
        seasonal_hist = F @ beta
        seasonal_future = _fourier(np.arange(len(y), len(y) + horizon, dtype=float),
                                   period) @ beta
        work = work - seasonal_hist
    s = pd.Series(work, index=series.index)
    window = max(2, min(7, len(s) // 3),
                 int(np.ceil((1.0 - params.changepoint_range) * len(s))))
    window = min(window, len(s))
    alpha = float(np.clip(0.3 * np.sqrt(params.flexibility), 0.02, 0.95))
    phi = 0.9
    level = s.iloc[0]
    for v in s.iloc[1:]:
        level = alpha * v + (1 - alpha) * level
    recent = s.tail(window)
    drift = (recent.iloc[-1] - recent.iloc[0]) / max(len(recent) - 1, 1)
    steps = np.arange(1, horizon + 1)
    values = level + drift * np.cumsum(phi ** steps) + seasonal_future
    fitted = s.rolling(window, min_periods=1).mean().to_numpy() + seasonal_hist
    if _log_space(mode):
        values, fitted = np.exp(values), np.exp(fitted)
    forecast = pd.Series(values, index=idx, name="forecast")
    resid_std = float(np.std(y - fitted, ddof=1) or series.std(ddof=1) or 1.0)
    lower, upper = _residual_band(forecast, resid_std, len(series))
    res = ForecastResult(series, forecast, lower, upper,
                         "SMA / Exponential Smoothing", notes=note,
                         meta={"window": window, "alpha": alpha,
                               "seasonality": mode or "none", "seasonal_periods": period})
    return _clip_nonneg(res, series)


def _forecast_linreg(series, horizon, freq, params=DEFAULT_PARAMS) -> ForecastResult:
    """Regression trend with changepoints (Changepoint Scale / Range) plus
    optional Fourier seasonality (auto: none). With a small scale it is the
    classic straight-line fit."""
    idx = _future_index(series, horizon, freq)
    mode, period, note = _season_plan(series, freq, params, None)
    y = series.to_numpy(dtype=float)
    work = np.log(y) if _log_space(mode) else y
    trend = _Trend(work, params, period)
    values = trend.predict(np.arange(len(y), len(y) + horizon))
    fitted = trend.fitted
    if _log_space(mode):
        values, fitted = np.exp(values), np.exp(fitted)
    forecast = pd.Series(values, index=idx, name="forecast")
    resid_std = float(np.std(y - fitted, ddof=1) or 1.0)
    lower, upper = _residual_band(forecast, resid_std, len(series))
    res = ForecastResult(series, forecast, lower, upper, "Linear Regression",
                         notes=note,
                         meta={"changepoints": len(trend.cps),
                               "seasonality": mode or "none", "seasonal_periods": period})
    return _clip_nonneg(res, series)


def _detrended(series: pd.Series, params: ForecastParams, log: bool):
    """(trend layer, remainder) for models that model what the trend leaves."""
    y = series.to_numpy(dtype=float)
    work = np.log(y) if log else y
    trend = _Trend(work, params)
    return trend, pd.Series(work - trend.fitted, index=series.index)


def _retrend(trend: "_Trend", remainder_future: np.ndarray, n: int, log: bool,
             idx) -> pd.Series:
    values = trend.predict(np.arange(n, n + len(remainder_future))) + remainder_future
    if log:
        values = np.exp(values)
    return pd.Series(values, index=idx, name="forecast")


def _forecast_holt_winters(series, horizon, freq, params=DEFAULT_PARAMS) -> ForecastResult:
    """Holt-Winters on what the shared changepoint trend leaves.

    The trend comes from the changepoint layer (Changepoint Scale / Range);
    Holt-Winters keeps a damped local trend whose smoothing is capped by the
    Changepoint Scale, and models the seasonal cycle (auto: multiplicative for
    positive data, else additive).
    """
    if not _statsmodels_available():
        res = _forecast_linreg(series, horizon, freq, params)
        res.method = "Holt-Winters"
        res.notes = "statsmodels not installed; fell back to Linear Regression."
        return res
    from statsmodels.tsa.holtwinters import ExponentialSmoothing
    idx = _future_index(series, horizon, freq)
    auto = "multiplicative" if (series > 0).all() else "additive"
    mode, period, note = _season_plan(series, freq, params, auto)
    log = _log_space(mode)
    try:
        trend, rem = _detrended(series, params, log)
        beta_max = float(np.clip(0.2 * params.flexibility, 0.01, 0.99))
        model = ExponentialSmoothing(
            rem, trend="add", damped_trend=True,
            # Multiplicative cycles are handled in log space (additive there).
            seasonal="add" if mode else None, seasonal_periods=period,
            initialization_method="estimated",
            bounds={"smoothing_trend": (0.0, beta_max)},
        ).fit()
        forecast = _retrend(trend, np.asarray(model.forecast(horizon)),
                            len(series), log, idx)
        fitted = trend.fitted + np.asarray(model.fittedvalues)
        fitted = np.exp(fitted) if log else fitted
        resid_std = float(np.std(series.to_numpy() - fitted, ddof=1)
                          or series.std(ddof=1) or 1.0)
        lower, upper = _residual_band(forecast, resid_std, len(series))
        res = ForecastResult(series, forecast, lower, upper, "Holt-Winters",
                             notes=note,
                             meta={"seasonal_periods": period,
                                   "seasonality": mode or "none",
                                   "smoothing_trend_max": beta_max})
        return _clip_nonneg(res, series)
    except Exception as exc:  # noqa: BLE001
        res = _forecast_linreg(series, horizon, freq, params)
        res.method = "Holt-Winters"
        res.notes = f"Holt-Winters failed ({exc}); fell back to Linear Regression."
        return res


def _forecast_sarimax(series, horizon, freq, params=DEFAULT_PARAMS) -> ForecastResult:
    """ARMA(1,1) with seasonal differencing on what the changepoint trend
    leaves (Changepoint Scale / Range set the trend; auto seasonality:
    additive; multiplicative runs in log space)."""
    if not _statsmodels_available():
        res = _forecast_linreg(series, horizon, freq, params)
        res.method = "SARIMAX / ARIMA"
        res.notes = "statsmodels not installed; fell back to Linear Regression."
        return res
    from statsmodels.tsa.statespace.sarimax import SARIMAX
    idx = _future_index(series, horizon, freq)
    mode, period, note = _season_plan(series, freq, params, "additive")
    log = _log_space(mode)
    order = (1, 0, 1)
    seasonal_order = (1, 1, 1, period) if mode else (0, 0, 0, 0)
    try:
        trend, rem = _detrended(series, params, log)
        model = SARIMAX(
            rem.to_numpy(), order=order, seasonal_order=seasonal_order,
            enforce_stationarity=False, enforce_invertibility=False,
        ).fit(disp=False)
        pred = model.get_forecast(steps=horizon)
        mean = np.asarray(pred.predicted_mean)
        ci = np.asarray(pred.conf_int(alpha=0.05))
        forecast = _retrend(trend, mean, len(series), log, idx)
        lower = _retrend(trend, ci[:, 0], len(series), log, idx).rename("lower")
        upper = _retrend(trend, ci[:, 1], len(series), log, idx).rename("upper")
        res = ForecastResult(series, forecast, lower, upper, "SARIMAX / ARIMA",
                             notes=note,
                             meta={"order": order, "seasonal_order": seasonal_order,
                                   "seasonality": mode or "none"})
        return _clip_nonneg(res, series)
    except Exception as exc:  # noqa: BLE001
        res = _forecast_linreg(series, horizon, freq, params)
        res.method = "SARIMAX / ARIMA"
        res.notes = f"SARIMAX failed ({exc}); fell back to Linear Regression."
        return res


def _build_lag_features(values: np.ndarray, lags: list[int],
                        roll: list[int]) -> tuple[np.ndarray, np.ndarray]:
    """Construct a supervised matrix from lag and rolling statistics."""
    n = len(values)
    start = max(max(lags), max(roll))
    rows, targets = [], []
    for t in range(start, n):
        feat = [values[t - l] for l in lags]
        for w in roll:
            window = values[t - w:t]
            feat.append(window.mean())
            feat.append(window.std(ddof=0))
        rows.append(feat)
        targets.append(values[t])
    return np.array(rows, dtype=float), np.array(targets, dtype=float)


def _make_boosting_regressor():
    backend = _boosting_backend()
    if backend == "xgboost":
        from xgboost import XGBRegressor
        return XGBRegressor(
            n_estimators=300, max_depth=4, learning_rate=0.05,
            subsample=0.9, colsample_bytree=0.9, random_state=0,
        ), backend
    if backend == "lightgbm":
        from lightgbm import LGBMRegressor
        return LGBMRegressor(
            n_estimators=400, max_depth=-1, num_leaves=31,
            learning_rate=0.05, subsample=0.9, random_state=0, verbose=-1,
        ), backend
    if backend == "sklearn":
        from sklearn.ensemble import GradientBoostingRegressor
        return GradientBoostingRegressor(
            n_estimators=300, max_depth=3, learning_rate=0.05, subsample=0.9,
            random_state=0,
        ), backend
    return None, None


def _forecast_boosting(series, horizon, freq, params=DEFAULT_PARAMS) -> ForecastResult:
    """Gradient boosting on lag / rolling features of what the changepoint
    trend leaves (trees cannot extrapolate a trend themselves). Seasonality
    adds the seasonal lag (auto: on); multiplicative runs in log space."""
    model, backend = _make_boosting_regressor()
    if model is None:
        res = _forecast_linreg(series, horizon, freq, params)
        res.method = "Gradient Boosting (lags)"
        res.notes = "No boosting backend installed; fell back to Linear Regression."
        return res
    idx = _future_index(series, horizon, freq)
    mode, period, note = _season_plan(series, freq, params, "additive")
    log = _log_space(mode)
    trend, rem = _detrended(series, params, log)
    y = rem.to_numpy(dtype=float)
    base_lags = {1, 2, 3}
    if mode:
        base_lags |= {7, period}
    lags = sorted(l for l in base_lags if l < len(y))
    roll_set = {3} | ({7, period} if mode else set())
    roll = sorted(w for w in roll_set if w < len(y)) or [min(3, len(y) - 1)]
    need = max(max(lags), max(roll)) + 2
    if len(y) < need:
        res = _forecast_holt_winters(series, horizon, freq, params)
        res.method = "Gradient Boosting (lags)"
        res.notes = (f"Not enough history for lag features (need ≥ {need}); "
                     "fell back to Holt-Winters.")
        return res
    X, target = _build_lag_features(y, lags, roll)
    try:
        model.fit(X, target)
    except Exception as exc:  # noqa: BLE001
        res = _forecast_holt_winters(series, horizon, freq, params)
        res.method = "Gradient Boosting (lags)"
        res.notes = f"Boosting failed ({exc}); fell back to Holt-Winters."
        return res
    resid = target - model.predict(X)
    resid_std = float(np.std(resid, ddof=1) or y.std(ddof=1) or 1.0)
    hist = list(y)
    preds = []
    for _ in range(horizon):
        feat = [hist[-l] for l in lags]
        for w in roll:
            window = np.array(hist[-w:])
            feat.append(window.mean())
            feat.append(window.std(ddof=0))
        yhat = float(model.predict(np.array([feat], dtype=float))[0])
        preds.append(yhat)
        hist.append(yhat)
    forecast = _retrend(trend, np.array(preds), len(series), log, idx)
    if log:  # residual spread in log space -> measure it in the data's units
        start = len(y) - len(target)
        fitted = np.exp(trend.fitted[start:] + (target - resid))
        resid_std = float(np.std(series.to_numpy()[start:] - fitted, ddof=1)
                          or series.std(ddof=1) or 1.0)
    lower, upper = _residual_band(forecast, resid_std, len(series))
    res = ForecastResult(series, forecast, lower, upper,
                         "Gradient Boosting (lags)", notes=note,
                         meta={"backend": backend, "lags": lags, "roll": roll,
                               "seasonality": mode or "none"})
    return _clip_nonneg(res, series)


def _forecast_prophet(series, horizon, freq, params=DEFAULT_PARAMS) -> ForecastResult:
    """Prophet with the settings passed straight through
    (``changepoint_prior_scale``, ``changepoint_range``, ``seasonality_mode``;
    ``none`` turns every seasonality off)."""
    if not _prophet_available():
        res = _forecast_holt_winters(series, horizon, freq, params)
        res.method = "Prophet"
        res.notes = ("Prophet not installed; fell back to Holt-Winters "
                     "(seasonal). Install `prophet` for full seasonality.")
        return res
    from prophet import Prophet
    idx = _future_index(series, horizon, freq)
    span_days = (series.index[-1] - series.index[0]).days or 1
    auto = "multiplicative" if (series > 0).all() else "additive"
    mode = auto if params.seasonality == "auto" else params.seasonality
    note = ""
    if mode == "multiplicative" and not (series > 0).all():
        mode, note = "additive", "Multiplicative seasonality needs positive values; used additive."
    on = mode != "none"
    try:
        train = pd.DataFrame({"ds": series.index, "y": series.to_numpy(dtype=float)})
        model = Prophet(
            daily_seasonality=on,
            weekly_seasonality=on,
            yearly_seasonality=on and (span_days >= 365 * 1.5),
            changepoint_prior_scale=params.changepoint_scale,
            changepoint_range=params.changepoint_range,
            seasonality_prior_scale=10.0,
            seasonality_mode=mode if on else "additive",
        )
        model.fit(train)
        future = model.make_future_dataframe(periods=horizon, freq=freq)
        pred = model.predict(future).set_index("ds")
        tail = pred.iloc[-horizon:]
        forecast = pd.Series(tail["yhat"].to_numpy(), index=idx, name="forecast")
        lower = pd.Series(tail["yhat_lower"].to_numpy(), index=idx, name="lower")
        upper = pd.Series(tail["yhat_upper"].to_numpy(), index=idx, name="upper")
        res = ForecastResult(series, forecast, lower, upper, "Prophet", notes=note,
                             meta={"changepoint_prior_scale": params.changepoint_scale,
                                   "changepoint_range": params.changepoint_range,
                                   "seasonality": mode})
        return _clip_nonneg(res, series)
    except Exception as exc:  # noqa: BLE001
        res = _forecast_holt_winters(series, horizon, freq, params)
        res.method = "Prophet"
        res.notes = f"Prophet failed ({exc}); fell back to Holt-Winters."
        return res


# Base (non-auto) methods available for dispatch and auto-selection.
_DISPATCH: dict[str, Callable] = {
    "SMA / Exponential Smoothing": _forecast_sma,
    "Linear Regression": _forecast_linreg,
    "Holt-Winters": _forecast_holt_winters,
    "SARIMAX / ARIMA": _forecast_sarimax,
    "Gradient Boosting (lags)": _forecast_boosting,
    "Prophet": _forecast_prophet,
}


# --------------------------------------------------------------------------- #
# Error metrics & backtesting for Auto (Best Fit)
# --------------------------------------------------------------------------- #
def rmse(actual: np.ndarray, pred: np.ndarray) -> float:
    actual, pred = np.asarray(actual, float), np.asarray(pred, float)
    return float(np.sqrt(np.mean((actual - pred) ** 2)))


def mape(actual: np.ndarray, pred: np.ndarray) -> float:
    """Mean Absolute Percentage Error in percent.

    Points where the actual value is (almost) zero have no defined percentage
    error and are left out. ``nan`` is returned when every point is excluded.
    """
    actual, pred = np.asarray(actual, float), np.asarray(pred, float)
    denom = np.where(np.abs(actual) < 1e-9, np.nan, np.abs(actual))
    ratio = np.abs((actual - pred) / denom)
    if not np.isfinite(ratio).any():
        return float("nan")
    return float(np.nanmean(ratio) * 100.0)


def _backtest_error(method: str, series: pd.Series, freq: str,
                    test_frac: float = 0.2,
                    params: ForecastParams = DEFAULT_PARAMS) -> Optional[float]:
    """Hold out the tail of the series and score a one-shot forecast by MAPE
    (%), using the same settings as the final forecast."""
    n = len(series)
    test_n = max(1, min(int(round(n * test_frac)), n - MIN_HISTORY_POINTS))
    if n - test_n < MIN_HISTORY_POINTS:
        return None
    train = series.iloc[:-test_n]
    actual = series.iloc[-test_n:]
    try:
        res = _DISPATCH[method](train, test_n, freq, params)
        pred = res.forecast.to_numpy()[:test_n]
        if len(pred) != len(actual) or not np.isfinite(pred).all():
            return None
        err = mape(actual.to_numpy(), pred)
        return err if np.isfinite(err) else None
    except Exception:  # noqa: BLE001
        return None


def _auto_select(series: pd.Series, horizon: int, freq: str,
                 params: ForecastParams = DEFAULT_PARAMS) -> ForecastResult:
    """Backtest every candidate with the same settings and forecast with the
    lowest-MAPE one."""
    candidates = [m for m in _DISPATCH if m != "Linear Regression"]
    # Linear Regression stays as a guaranteed fallback candidate too.
    candidates.append("Linear Regression")
    scores: dict[str, float] = {}
    for method in candidates:
        err = _backtest_error(method, series, freq, params=params)
        if err is not None and np.isfinite(err):
            scores[method] = err
    if not scores:
        res = _forecast_holt_winters(series, horizon, freq, params)
        res.method = f"{AUTO_METHOD} → Holt-Winters"
        res.notes = "Backtesting inconclusive; defaulted to Holt-Winters."
        return res
    best = min(scores, key=scores.get)
    res = _DISPATCH[best](series, horizon, freq, params)
    # The ranking is kept as data (MAPE in percent, per candidate model) so the
    # UI can word it in the active language. ``res.notes`` only carries the
    # model's own fallback warnings, if any.
    res.meta["model_used"] = res.method
    res.method = f"{AUTO_METHOD} → {res.method}"
    res.meta["auto_scores"] = scores
    res.meta["auto_choice"] = best
    res.meta["error_metric"] = "MAPE"
    res.meta["backtest_mape"] = scores[best]
    return res


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #
def forecast(series: pd.Series, horizon_days: int, method: str,
             freq: str = "D",
             params: Optional[ForecastParams] = None) -> ForecastResult:
    """Run the selected forecasting method over ``horizon_days`` steps.

    ``params`` (Seasonality / Changepoint Scale / Changepoint Range) applies to
    every method, including each candidate that Auto (Best Fit) backtests.
    """
    params = params or DEFAULT_PARAMS
    if len(series) < MIN_HISTORY_POINTS:
        raise ValueError(
            f"Need at least {MIN_HISTORY_POINTS} historical points to forecast; "
            f"got {len(series)}."
        )
    series = series.sort_index().astype(float)
    series = series[~series.index.duplicated(keep="first")]
    if method == AUTO_METHOD:
        result = _auto_select(series, int(horizon_days), freq, params)
    elif method in _DISPATCH:
        result = _DISPATCH[method](series, int(horizon_days), freq, params)
        # One extra backtest so a manually chosen model also reports its error.
        result.meta["model_used"] = result.method
        result.meta["error_metric"] = "MAPE"
        result.meta["backtest_mape"] = _backtest_error(method, series, freq,
                                                       params=params)
    else:
        raise ValueError(f"Unknown forecasting method: {method!r}")
    result.meta["params"] = params.as_dict()
    result.meta.setdefault("unit", series.attrs.get("unit", ""))
    result.meta.setdefault("device", series.attrs.get("device", ""))
    return result


def days_until_breach(result: ForecastResult, threshold: float) -> Optional[int]:
    """Days from the last history date until the forecast first crosses threshold.

    Retained for callers that still track thresholds. Returns None if no breach
    occurs within the forecast horizon.
    """
    future = result.forecast
    breaching = future[future >= threshold]
    if breaching.empty:
        return None
    first = breaching.index[0]
    last_history = result.history.index[-1]
    return max(0, (first - last_history).days)
