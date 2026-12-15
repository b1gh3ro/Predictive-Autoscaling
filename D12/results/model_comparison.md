Forecast of the next 60 s peak at quantile 0.9, on unseen days 47-60 (167,312 busy moments). Lower loss is better; 'high enough' should be near 90%.

| model | forecast error (pinball) | high enough | ms per forecast |
|---|---|---|---|
| next minute = now | 1.402 | 12.7% | 0.000 |
| gradient-boosted trees (ours) | 0.211 | 91.5% | 0.082 |
| linear | 0.344 | 86.1% | 0.010 |
| MLP (2 x 64) | 0.212 | 90.5% | 0.031 |
| LSTM (raw 15-min history) | 0.219 | 91.8% | 0.360 |
