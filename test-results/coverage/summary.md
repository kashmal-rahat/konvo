# Coverage summary

Branch coverage from `make test` (unit + integration tests). Line-level data: `coverage.xml`.

| Scope | Gate | Coverage |
|---|---|---|
| `scheduling_api/domain/` | 100% | 100% |
| `scheduling_api/` | 90% | 94% |
| `riverbend_agent/` | 90% | 96% |
| `conversation_gateway/` | 90% | 94% |
| All measured code | — | 93% |

## Files below 100%

| Name                                                                                   |    Stmts |     Miss |   Branch |   BrPart |   Cover |   Missing |
|--------------------------------------------------------------------------------------- | -------: | -------: | -------: | -------: | ------: | --------: |
| evals/riverbend\_evals/probe\_models.py                                                |       45 |       45 |        8 |        0 |      0% |      9-78 |
| evals/riverbend\_evals/run\_evals.py                                                   |       94 |       94 |       10 |        0 |      0% |     9-180 |
| services/scheduling\_api/src/scheduling\_api/main.py                                   |       38 |       13 |        2 |        1 |     65% |30-\>32, 37-42, 54-64 |
| services/scheduling\_api/src/scheduling\_api/adapters/http/openapi\_export.py          |       64 |       23 |       22 |        5 |     67% |50, 53, 57, 67-\>55, 83-86, 90-118, 122 |
| evals/riverbend\_evals/world.py                                                        |       95 |       22 |       12 |        2 |     70% |78-79, 144, 149-184, 189 |
| evals/riverbend\_evals/checks.py                                                       |      206 |       43 |      120 |       27 |     73% |68-69, 73, 96, 98, 100, 102, 128, 131, 133, 136, 138, 144, 148, 151, 154-162, 165, 167-168, 170-171, 175-181, 220, 236-\>235, 264, 267-268, 307-\>309, 309-\>306, 313-\>312, 316-318, 322-\>321 |
| services/scheduling\_api/src/scheduling\_api/adapters/clock.py                         |       19 |        3 |        4 |        0 |     78% |     32-34 |
| services/scheduling\_api/src/scheduling\_api/adapters/http/dependencies.py             |      112 |       18 |        6 |        1 |     81% |103-104, 110-113, 265-292 |
| evals/riverbend\_evals/runner.py                                                       |      121 |       21 |       16 |        3 |     81% |25, 58-64, 104-106, 117-\>123, 119-121, 134-135, 144-146, 210, 221-224 |
| evals/riverbend\_evals/harness.py                                                      |      169 |       24 |       54 |       14 |     82% |87, 89, 95-96, 101, 111-123, 156, 160, 169, 173, 175, 177, 188, 229-230, 233-234, 283, 299-\>286, 302-303, 308 |
| services/conversation\_gateway/src/conversation\_gateway/stub\_llm.py                  |      356 |       37 |      216 |       29 |     86% |38, 55-\>70, 62-\>61, 84, 96-\>85, 98-\>85, 138, 145-\>139, 147-\>139, 149-\>139, 161, 168, 216, 223, 225, 309-\>311, 396-405, 428-\>448, 506-\>510, 508-\>506, 510-\>523, 539-557, 615, 619, 644, 658, 722-735 |
| evals/riverbend\_evals/simulate.py                                                     |       31 |        4 |        4 |        1 |     86% |37, 58-59, 67 |
| evals/riverbend\_evals/judge.py                                                        |      101 |       13 |        8 |        2 |     86% |134-144, 172, 174-175, 177-178, 257-258 |
| evals/riverbend\_evals/report.py                                                       |       75 |        7 |       30 |        7 |     87% |23, 44, 85-\>88, 119-120, 128, 139-\>141, 142-143 |
| services/scheduling\_api/src/scheduling\_api/adapters/http/auth.py                     |      144 |       10 |       46 |       11 |     89% |42, 44-\>48, 45-\>44, 50, 53, 56, 91-\>98, 106-\>112, 108-\>112, 119-120, 124-130, 186, 233 |
| packages/riverbend\_agent/src/riverbend\_agent/client/auth.py                          |       55 |        4 |       10 |        3 |     89% |46-47, 52, 83 |
| packages/riverbend\_agent/src/riverbend\_agent/client/screening.py                     |      224 |       18 |       74 |       12 |     89% |123-135, 146, 158, 172-173, 178-\>188, 181, 232-\>exit, 251-252, 315-\>317, 317-\>319, 319-\>321, 396-\>398, 428-432 |
| packages/riverbend\_agent/src/riverbend\_agent/adk\_callbacks/before\_agent.py         |       66 |        4 |       18 |        3 |     89% |65, 124, 157-158 |
| services/scheduling\_api/src/scheduling\_api/config.py                                 |       86 |        7 |       26 |        5 |     89% |25, 85, 96-97, 132-133, 149 |
| services/scheduling\_api/src/scheduling\_api/adapters/http/routers/appointments.py     |      123 |        7 |       14 |        7 |     90% |77, 386, 390, 485, 488, 647, 650 |
| packages/riverbend\_agent/src/riverbend\_agent/tools/commit.py                         |      150 |       12 |       38 |        5 |     90% |100-101, 150-154, 200, 207-208, 251, 280, 366 |
| services/scheduling\_api/src/scheduling\_api/adapters/http/idempotency.py              |       75 |        6 |       16 |        3 |     90% |77, 129, 160-161, 176-177 |
| services/scheduling\_api/src/scheduling\_api/adapters/http/errors.py                   |      133 |        9 |       40 |        8 |     90% |129, 172, 175, 184, 189, 284-285, 287-288, 293-\>296 |
| services/conversation\_gateway/src/conversation\_gateway/persistence/session\_lock.py  |       72 |        4 |       12 |        2 |     90% |180-183, 188-\>exit |
| services/scheduling\_api/src/scheduling\_api/adapters/http/app.py                      |       63 |        3 |       12 |        4 |     91% |55-56, 61, 63-\>exit, 72-\>75 |
| services/conversation\_gateway/src/conversation\_gateway/http/errors.py                |       55 |        4 |       10 |        2 |     91% |56-\>59, 121-122, 135-136 |
| packages/riverbend\_agent/src/riverbend\_agent/tools/proposals.py                      |      141 |       10 |       48 |        6 |     92% |297, 318-319, 452, 467, 477, 492-493, 497, 504 |
| services/conversation\_gateway/src/conversation\_gateway/persistence/session\_store.py |       63 |        2 |        8 |        4 |     92% |28, 99, 161-\>exit, 172-\>exit |
| evals/riverbend\_evals/cases.py                                                        |       93 |        6 |       14 |        3 |     92% |109-110, 129-130, 135-136 |
| evals/tests/scripted.py                                                                |       31 |        2 |        6 |        1 |     92% |     58-59 |
| services/conversation\_gateway/src/conversation\_gateway/config.py                     |      253 |       14 |       84 |       12 |     92% |45, 186, 210, 221, 295-296, 318-322, 325, 329, 331, 333, 360-361, 419-\>exit |
| services/scheduling\_api/src/scheduling\_api/adapters/persistence/repository.py        |      265 |       12 |       66 |       11 |     93% |158, 293, 431, 468, 476, 522, 576, 810-811, 863-\>866, 884-885, 923 |
| services/conversation\_gateway/src/conversation\_gateway/chat/service.py               |      512 |       26 |      182 |       15 |     93% |310, 339-\>343, 341-\>340, 362-368, 420-421, 430-\>exit, 445, 463, 502, 703-717, 812, 861-\>853, 992-\>exit, 1006-1007, 1110-\>1119, 1112-\>1119, 1228, 1232-1252 |
| services/conversation\_gateway/src/conversation\_gateway/security/masking.py           |       79 |        4 |       10 |        2 |     93% |112-113, 128, 142 |
| services/conversation\_gateway/src/conversation\_gateway/observability/logging.py      |       78 |        3 |       28 |        4 |     93% |93-\>99, 100, 102, 104 |
| packages/riverbend\_agent/src/riverbend\_agent/client/http\_client.py                  |      219 |        9 |       70 |        6 |     94% |67, 224, 308-309, 335, 347-349, 354 |
| packages/riverbend\_agent/src/riverbend\_agent/config.py                               |      137 |        6 |       38 |        4 |     94% |92, 107, 114-115, 181-182 |
| packages/riverbend\_agent/src/riverbend\_agent/resilience.py                           |      309 |       15 |       76 |        5 |     94% |217, 497-498, 501-\>504, 513-515, 555-557, 564-569, 582-\>585 |
| services/scheduling\_api/src/scheduling\_api/adapters/http/logging.py                  |       74 |        2 |       22 |        3 |     95% |94, 174, 175-\>181 |
| packages/riverbend\_agent/src/riverbend\_agent/tools/\_common.py                       |      112 |        2 |       38 |        5 |     95% |109, 201-\>203, 214-\>216, 245-\>247, 256 |
| services/scheduling\_api/src/scheduling\_api/application/use\_cases.py                 |      229 |        5 |       24 |        5 |     96% |318, 420, 482, 526, 582 |
| services/scheduling\_api/src/scheduling\_api/adapters/catalog/seed\_catalog.py         |       50 |        1 |        8 |        1 |     97% |       131 |
| services/conversation\_gateway/src/conversation\_gateway/main.py                       |       26 |        0 |        4 |        1 |     97% |   30-\>32 |
| services/conversation\_gateway/src/conversation\_gateway/http/app.py                   |      240 |        5 |       64 |        5 |     97% |104, 372-\>374, 375-\>exit, 576, 590-592, 597-\>611 |
| packages/riverbend\_agent/src/riverbend\_agent/adk\_callbacks/audit.py                 |       74 |        1 |       28 |        2 |     97% |81, 115-\>117 |
| packages/riverbend\_agent/src/riverbend\_agent/policy/screening.py                     |      106 |        2 |       30 |        2 |     97% |  282, 302 |
| services/conversation\_gateway/src/conversation\_gateway/purge.py                      |       32 |        0 |        2 |        1 |     97% |   66-\>68 |
| services/conversation\_gateway/src/conversation\_gateway/degraded.py                   |       52 |        1 |       20 |        1 |     97% |        74 |
| packages/riverbend\_agent/src/riverbend\_agent/pending.py                              |      138 |        2 |       14 |        2 |     97% |  174, 182 |
| services/scheduling\_api/src/scheduling\_api/adapters/persistence/in\_memory.py        |      207 |        2 |       60 |        4 |     98% |231, 278, 548-\>551, 595-\>602 |
| packages/riverbend\_agent/src/riverbend\_agent/agent.py                                |       89 |        1 |       20 |        1 |     98% |       115 |
| packages/riverbend\_agent/src/riverbend\_agent/state.py                                |      326 |        2 |       82 |        5 |     98% |52, 256, 476-\>exit, 606-\>608, 608-\>610 |
| packages/riverbend\_agent/src/riverbend\_agent/policy/time\_detector.py                |       53 |        0 |       16 |        1 |     99% |   83-\>79 |
| evals/tests/test\_harness\_and\_checks.py                                              |      187 |        1 |        6 |        1 |     99% |       125 |
| services/conversation\_gateway/src/conversation\_gateway/http/dependencies.py          |       97 |        0 |       10 |        1 |     99% |   73-\>75 |
| packages/riverbend\_agent/src/riverbend\_agent/adk\_callbacks/before\_tool.py          |      113 |        0 |       42 |        1 |     99% | 175-\>177 |
| **TOTAL**                                                                              | **10438** |  **591** | **2572** |  **272** | **93%** |           |

85 files skipped due to complete coverage.
