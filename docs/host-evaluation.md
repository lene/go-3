# Training hosts, metrics and images: an evaluation

Written on 2026-12-20 for story 22 (#265). It answers four questions: is there a better GPU for
the training on AWS, a better provider than AWS, a reason to use WandB, and a reason to build our
own machine image? Prices are those of that day in USD, without tax, and change; the sources are
at the end. The L4 was tested the same day; sizes up to 9 prefer it since 0.7.111, every size
since 0.7.118. Cost per promoted generation and games at a time were measured up to 2026-12-22.

## Recommendations

| Question | Recommendation |
|---|---|
| GPU | The L4 (g6) in Paris for every size, with the T4 (g4dn) when none is free: it plays 2.9 times as fast for 1.5 times the price, and a promoted generation of size 9 costs about a sixth (below) |
| Games at a time | 32 (`--parallel`, the default) on the L4: 64 plays no more games per hour |
| Provider | Stay on AWS spot. Only Vast.ai has similar prices, on machines that should not get our AWS access |
| WandB | No. The dashboard already shows what it would, and it adds an account and a secret key on every host |
| Own machine image | No. It saves about 2.5 minutes per start, 0.15 USD in this month so far, and can cost up to 3.75 USD a month to store |
| Quota | 24 spot vCPUs in Paris instead of 16, which four hosts use up (free; approved on 2026-12-20) |

## What we pay today

All runs so far were on one T4, nearly all on the g4dn.xlarge in eu-west-3 (Paris): 48 runs, 288
hours, 26.15 USD as the ledger counts it. The ledger counts the spot max price, 1.2 times the
price at the launch, so the bill is lower.

| Size | Hours | USD | Promotions | USD per promotion |
|---|---|---|---|---|
| 5 | 27 | 2.47 | 27 | 0.09 |
| 7 | 80 | 7.22 | 19 | 0.38 |
| 9 | 145 | 13.06 | 2 | 6.53 |
| 11 | 21 | 1.90 | 0 | – |
| 13 | 15 | 1.49 | 0 | – |

Promotions are too few and too uneven to compare hosts by. The cost per 1000 self-play games of
one size, with the same simulations, compares them as well and needs one batch instead of days.

For size 7 on the T4 (200 games, 200 simulations, `--parallel 32`), before and after the change of
0.7.103, which starts a new game as soon as one ends:

| Code | Batch | Games per hour | GPU load | USD per 1000 games |
|---|---|---|---|---|
| before, mean of 8 batches | 5490 s | 131 | 47% | 0.60 |
| since 0.7.103, 1 batch | 4622 s | 156 | 68% | 0.51 |

That is 1.19 times the speed, less than the 1.9 times measured on a laptop. The 156 games per hour
are what another host is compared with.

Two facts matter for every alternative:

- **Reclaims.** 28 of the 48 runs ended with a spot reclaim, one per 10 hours. Each costs the
  start of a new host, about 6.5 minutes, and the games that were being played: up to 15 minutes
  of work for size 7, and up to 2 h 45 min for size 11.
- **Paris is the exception.** The g4dn.xlarge costs 0.063 USD/h there, and 0.12 to 0.37 USD/h in
  the other 17 regions that have it. Over the last 60 days the price in Paris was between 0.062
  and 0.211 USD/h, so it can go up again.

## GPUs on AWS

`Total` adds the 0.016 USD/h for the disk and the IP address. `Must be faster` is how many times
as fast as the T4 a host must play to cost the same per game.

| Host | GPU | Spot USD/h | Total | Must be faster |
|---|---|---|---|---|
| g4dn.xlarge | T4 | 0.0633 | 0.079 | 1.0 |
| g4dn.2xlarge | T4, 8 vCPUs | 0.0892 | 0.105 | 1.3 |
| **g6.xlarge** | **L4** | **0.1031** | **0.119** | **1.5** |
| g5.xlarge | A10G | 0.5001 | 0.516 | 6.5 |
| g7.2xlarge | RTX PRO 4500 | 0.8260 | 0.842 | 10.6 |
| g6e.xlarge | L40S | 1.4134 | 1.429 | 18 |

- **L4:** AWS claims up to 2 times the T4's inference speed. A paper measured 2.8 times for
  ResNet-50 in FP32, our precision, at the best batch size of each GPU. At 2 times a game would
  cost 25% less than on the T4, at 2.8 times 46% less, and a batch would take half the time or
  less.
- **A10G:** AWS measured 2.4 times the T4 for ResNet-50 in FP32 at batches of 8 to 32. It must
  reach 6.5 times, so it is out, and so is everything dearer.
- **More vCPUs** do not help: the search uses 0.3 to 0.7 of a core.
- **Availability** speaks against the L4. AWS puts its monthly interruption rate in Paris at 15
  to 20%, against under 5% for the T4. Its spot placement score was 1 of 10, against 9 for the
  offers that our launches choose from. Our own reclaims show that the T4's 5% is optimistic.

### The L4 test

None of these figures is for our network, whose convolutions are three-dimensional, so size 7 ran
on a g6.xlarge in Paris on 2026-12-20, with the settings of the T4 above:

| Host | Batch | Games per hour | GPU load | USD per 1000 games |
|---|---|---|---|---|
| T4, 1 batch | 4622 s | 156 | 68% | 0.51 |
| L4, 1 batch | 1585 s | 455 | 49% | 0.26 |

AWS reclaimed the host after 63 minutes, in which it had promoted two generations. It is one host,
so how long an L4 lasts is not known yet. What a reclaim costs:

- **The start** of the next host, about 6 minutes.
- **The games being played**, before 0.7.112. They start together and take about as long as each
  other, so a reclaim lost up to one game's time. Finished games were kept.

| Size | A game on the T4 | On the L4, at 2.9 times the speed |
|---|---|---|
| 7 | 12 min | 4 min (measured) |
| 9 | 55 min | 19 min |
| 11 | 2 h 41 min | 55 min |
| 13 | 7 h 25 min | 2 h 33 min |

For size 7 the L4 is cheaper as long as more than half of its time goes into games that end,
which takes a life of about 17 minutes. The 63 minutes of the test were used to 87%. For sizes 11
and 13 a host that lasts an hour or so would finish few games or none, and even on the T4 size 13
lost 5.6 hours of play to one reclaim.

**A higher bid does not help.** AWS ended every spot host of that day with
`instance-terminated-no-capacity`, none because of the price, which rose by 2% at most in three
days. What helps:

- more kinds of L4 host, since each has its own capacity: the g6.2xlarge (0.126 USD/h) and
  g6.4xlarge (0.174) are still cheaper per game than the T4, and are tried after the g6.xlarge;
- saving the moves of the games that are being played, since 0.7.112: the next host goes on from
  them, so that a reclaim costs the start and the move being searched, 12 seconds at size 13 on
  the T4, instead of up to a whole game;
- letting AWS choose among the L4 offers, since 0.7.115: one EC2 Fleet request for all of a
  region's L4 offers, which launches the one with the most spare capacity at the lowest price.
  On 2026-12-21 three run-instances failed in a row with `InsufficientInstanceCapacity` at
  placement score 9, each AWS answer suggesting the zone that had just failed; AWS knows which
  pools are free, the launcher learned it only by failing.

**The L4 is often not to be had.** From the evening of 2026-12-22 to that of 2026-12-23, AWS
filled 4 of the 51 fleet requests that the account made for an L4 in Paris, all four with a
g6.2xlarge in eu-west-3b, and all 10 for a T4. No other region has an L4 below 0.63 USD/h, which
costs more per game than the T4 in Paris. A launch without a chosen GPU then takes a T4 at once
and keeps it to its end; one with the GPU L4 fails or, since 0.8.7 and with relaunches,
waits in its Auto Scaling group for an L4, within its hours.

### Cost per promoted generation

Every cloud run up to 2026-12-22, from the dashboard's runs list: the cost as settled or shown,
the hours, and the generations each run promoted.

| Size | GPU | Runs | Hours | Cost | Promotions | USD per promotion | Hours per promotion |
|---|---|---|---|---|---|---|---|
| 7 | T4 | 18 | 103.8 | 9.68 USD | 21 | 0.46 | 4.9 |
| 7 | L4 | 3 | 1.5 | 0.24 USD | 3 | 0.08 | 0.5 |
| 9 | T4 | 34 | 175.4 | 16.01 USD | 3 | 5.34 | 58.5 |
| 9 | L4 | 3 | 19.9 | 4.08 USD | 5 | 0.82 | 4.0 |
| 11 | L4 | 5 | 13.1 | 2.22 USD | 1 | 2.22 | 13.1 |
| 13 | L4 | 1 | 15.0 | 2.75 USD | 1 | 2.75 | 15.0 |

The T4 rows include the runs before 0.7.112, which lost the games being played at each reclaim,
and size 9 on the T4 lost most of its 34 runs that way; the L4 rows are few runs. The difference
is still large: on the L4 a promoted generation of size 9 cost a sixth and took a fifteenth of
the time. The T4 runs of sizes 11 (25.5 h, 2.32 USD) and 13 (23.5 h, 2.50 USD) promoted none.

### Games at a time

The L4's GPU was busy about half of the time at `--parallel` 32, so size 11 ran one self-play
batch at 32 and one at 64 on a g6.2xlarge in Paris (2026-12-21 and 22):

| `--parallel` | A game | Games per hour | GPU load |
|---|---|---|---|
| 32 | about 50 min | 38 | about 55% |
| 64 | about 100 min | 38 | about 55% |

Twice the games at a time made each game take twice as long: the GPU is not what limits it, and
the 8 vCPUs that run the searches are the likely limit. 32 stays the default. The run at 64 was
reclaimed once, which the next run took up from the saved moves, and was stopped once the
first fresh games had ended.

## Other providers

The T4 in Paris at 0.079 USD/h is the one to beat.

| Provider | Cheapest fitting offers, USD/h | Interruptible | Verdict |
|---|---|---|---|
| Lambda (lambda.ai) | Quadro RTX 6000 0.69, A6000 1.09, A10 1.29 | none on the price page | 9 times our price |
| RunPod | RTX A5000 0.27, RTX 3090 0.50, L4 0.69, RTX 4090 0.89 | no | 3.4 times and more |
| Google Cloud | L4 host 0.42, T4 0.21 plus 0.10 for its host | yes, up to 120 s notice | 4 times and more |
| Azure | T4 host 0.15 (westus3), 0.16 (swedencentral), 0.35 (westeurope) | yes | 2 times and more for the same GPU |
| Vast.ai | RTX 3060 0.07, RTX A4000 0.11, RTX 4070 Super 0.11, RTX 3090 0.26, RTX 4090 0.47 (median) | yes, about 20 to 45% less | similar price, see below |

The Google prices are those of the region that its page shows first. Two Azure listings near 0.07
USD/h are left out: a region with restricted access and an edge zone.

**Vast.ai** rents out other people's machines. An RTX A4000 without interruptions costs 1.4 times
our T4, so it could win. Against it:

- The host needs write access to the model bucket. On AWS that comes from the machine's role,
  without a stored key. Vast.ai's own security page advises against credentials on its machines.
- `cloud-run` is built on AWS: spot offers, deadlines, the stop marker, reclaim notices and the
  ledger. All of that would have to be written again.
- The machines differ in CPU, disk and network, and traffic costs extra.

It becomes worth another look if Paris goes back above about 0.20 USD/h. The first step then is a
way to hand out short-lived upload links instead of credentials.

## WandB

WandB, now part of CoreWeave Forge, records training metrics and draws them in a browser. The
free plan is for personal development and small projects, with 5 GB of storage a month, which is
plenty here. The client can also record offline (`WANDB_MODE=offline`).

| It offers | We have |
|---|---|
| Loss curves | `training.json` of each generation and the dashboard; a training stops after a few epochs |
| Comparing runs | The match log, promotions, and the strength charts against the bots |
| GPU load | The `gpu:` field in every host log |
| Alerts, sharing | The public status page; no alerts |

What decides a run here is the match against the parent generation, not the loss, and WandB knows
nothing about matches. It would add an account, a secret key on every host and a service that has
to be reachable. It would be worth another look for a search over network shapes or learning
rates, where many short trainings are compared by their loss.

## Our own machine image

A host of 2026-12-20 took 6.5 minutes from its launch to the start of the loop:

| Step | Seconds | Would an own image save it? |
|---|---|---|
| Boot | 91 | no |
| JDK | 88 | yes |
| cuDNN | 25 | yes |
| Python environment | 28 | yes, until `uv.lock` changes |
| Engine build | 107 | no, it depends on the commit |
| Models and records | 43 | no |
| Rest | 4 | no |

- **Saving:** 141 seconds per start. For the 48 starts of this month that is 1.9 hours, or 0.15
  USD.
- **Cost:** the base image is 75 GB. Its snapshot costs 0.05 USD per GB and month, so up to 3.75
  USD a month in each region. Fast snapshot restore, 0.75 USD per hour and zone, is far too dear.
  Without it, blocks are read from the snapshot on first use, which takes back part of the saving.
- **Upkeep:** AWS updates the base image often (the current one is two days old). An own image
  must be rebuilt for each update and for every change of the JDK, cuDNN or `uv.lock`.

To shorten the start later, the engine build is the better target: the first host of a commit
could store the built engine in the bucket for the next one. That saves 107 seconds and needs no
image.

## Next steps

Each needs the user's decision; the tests cost money.

1. **The L4 for sizes 11 and 13:** done in 0.7.118, `cloud-run` chooses the host by the cost per
   game for every size, since the games in progress survive a reclaim.
2. **Shorter start:** done in 0.7.118, the first host of a commit keeps its staged engine in the
   bucket (454 MB, 7 days) and the next ones of the commit take it instead of building it for
   97 s. The transfer from Frankfurt to Paris, 0.02 USD per GB, costs about 0.009 USD per start,
   more than the 97 s of a host at 0.12 USD/h (0.003 USD): the gain is the time, not the money.
3. **Games at a time:** done, 64 plays no more games per hour than 32 on the L4
   ([Games at a time](#games-at-a-time)); 32 stays the default.
4. **Look again** when the T4 in Paris costs more than 0.12 USD/h for a week, since other regions
   are then as cheap.

## Sources

Read on 2026-12-20. AWS spot prices, quotas, placement scores and price history come from the AWS
API of our account, our own figures from the ledger and the host logs.

- AWS: [G6 instances](https://aws.amazon.com/ec2/instance-types/g6/),
  [G5 against G4dn](https://aws.amazon.com/blogs/machine-learning/achieve-four-times-higher-ml-inference-throughput-at-three-times-lower-cost-per-inference-with-amazon-ec2-g5-instances-for-nlp-and-cv-pytorch-models/),
  [Spot Instance Advisor](https://aws.amazon.com/ec2/spot/instance-advisor/),
  [EBS prices](https://aws.amazon.com/ebs/pricing/),
  [volume initialization](https://docs.aws.amazon.com/ebs/latest/userguide/ebs-initialize.html)
- T4 and L4 measured: [DEEP-GAP, arXiv 2604.14552](https://arxiv.org/html/2604.14552)
- [Lambda prices](https://lambda.ai/service/gpu-cloud/pricing)
- [RunPod prices](https://www.runpod.io/pricing)
- Google Cloud: [spot prices](https://cloud.google.com/spot-vms/pricing),
  [spot machines](https://cloud.google.com/compute/docs/instances/spot)
- Azure: [retail prices API](https://prices.azure.com/api/retail/prices), `Standard_NC4as_T4_v3`
- Vast.ai: [prices](https://vast.ai/pricing), live offers of its search API (one GPU, verified,
  reliability 98% or more, 4 CPU cores or more),
  [security](https://docs.vast.ai/documentation/reference/faq/security)
- WandB: [prices](https://wandb.ai/site/pricing),
  [environment variables](https://docs.wandb.ai/models/track/environment-variables)
