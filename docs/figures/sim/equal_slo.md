| policy family | replica-h at 97% SLO | replica-h at 98% SLO | replica-h at 99% SLO | best point |
|---|---|---|---|---|
| static | 1739 | 2738 | 3622 | 99.46% at 4032 h |
| CPU HPA | 718 | 879 | 1157 | 99.46% at 1917 h |
| KEDA (300 s scale-down window) | 757 | 807 | 1102 | 99.42% at 1552 h |
| KEDA (60 s scale-down window) | 797 | 901 | not reached | 98.41% at 1139 h |
| EWMA-UCB | 732 | 840 | 1554 | 99.06% at 1679 h |
| predictive (rate) | 622 | 702 | 968 | 99.08% at 1061 h |
| predictive (rate + length) | 615 | 693 | 914 | 99.00% at 915 h |
| oracle | 461 | 463 | 465 | 100.00% at 670 h |
