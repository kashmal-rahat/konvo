# Coverage summary

Branch coverage from `make test` (unit + integration tests). Line-level data: `coverage.xml`.

| Scope | Gate | Coverage |
|---|---|---|
| `scheduling_api/domain/` | 100% | 100% |
| `scheduling_api/` | 90% | 94% |
| `riverbend_agent/` | 90% | 95% |
| `conversation_gateway/` | 90% | 94% |
| All measured code | — | 91% |

## Files below 100%

| Name                                                                                   |    Stmts |     Miss |   Branch |   BrPart |   Cover |   Missing |
|--------------------------------------------------------------------------------------- | -------: | -------: | -------: | -------: | ------: | --------: |
| evals/riverbend\_evals/probe\_models.py                                                |       45 |       45 |        8 |        0 |      0% |      9-78 |
| evals/riverbend\_evals/run\_evals.py                                                   |       94 |       94 |       10 |        0 |      0% |     9-180 |
| evals/riverbend\_evals/voice/run.py                                                    |       89 |       89 |       14 |        0 |      0% |    11-173 |
| evals/riverbend\_evals/voice/report.py                                                 |       78 |       35 |       16 |        0 |     50% |92-106, 110, 114, 120-211, 215 |
| evals/riverbend\_evals/voice/call.py                                                   |      403 |      156 |      138 |       20 |     53% |212-214, 223, 227-228, 233-\>exit, 264-265, 271-274, 280, 314-315, 319, 328, 330, 333-342, 345-\>347, 347-\>355, 351-354, 355-\>357, 357-\>exit, 364-385, 389-405, 408-442, 446-462, 466, 470-473, 485, 487-488, 495-498, 509-566, 571, 582-605, 620, 629-630, 646, 648-654 |
| evals/riverbend\_evals/voice/runner.py                                                 |      125 |       38 |       16 |        3 |     64% |76-78, 116-118, 126-140, 217-227, 237-242, 256, 271-286 |
| services/scheduling\_api/src/scheduling\_api/main.py                                   |       38 |       13 |        2 |        1 |     65% |30-\>32, 37-42, 54-64 |
| services/scheduling\_api/src/scheduling\_api/adapters/http/openapi\_export.py          |       64 |       23 |       22 |        5 |     67% |50, 53, 57, 67-\>55, 83-86, 90-118, 122 |
| evals/riverbend\_evals/world.py                                                        |       95 |       22 |       12 |        2 |     70% |78-79, 144, 149-184, 189 |
| evals/riverbend\_evals/checks.py                                                       |      208 |       43 |      120 |       27 |     73% |69-70, 74, 97, 99, 101, 103, 138, 141, 143, 146, 148, 154, 158, 161, 164-172, 175, 177-178, 180-181, 185-191, 230, 246-\>245, 274, 277-278, 317-\>319, 319-\>316, 323-\>322, 326-328, 332-\>331 |
| evals/riverbend\_evals/voice/audio.py                                                  |       96 |       21 |       14 |        2 |     75% |58-\>60, 82, 112, 116-123, 127-152 |
| services/scheduling\_api/src/scheduling\_api/adapters/clock.py                         |       19 |        3 |        4 |        0 |     78% |     32-34 |
| services/scheduling\_api/src/scheduling\_api/adapters/http/dependencies.py             |      112 |       18 |        6 |        1 |     81% |103-104, 110-113, 265-292 |
| evals/riverbend\_evals/runner.py                                                       |      121 |       21 |       16 |        3 |     81% |25, 58-64, 104-106, 117-\>123, 119-121, 134-135, 144-146, 210, 221-224 |
| evals/riverbend\_evals/harness.py                                                      |      169 |       23 |       54 |       14 |     83% |87, 89, 95-96, 111-123, 156, 160, 169, 173, 175, 177, 188, 229-230, 233-234, 283, 299-\>286, 302-303, 308 |
| evals/riverbend\_evals/voice/cases.py                                                  |       58 |        8 |       12 |        4 |     83% |80-81, 91-92, 97-98, 100-101 |
| evals/riverbend\_evals/voice/checks.py                                                 |      109 |       11 |       44 |       11 |     86% |67-\>69, 76-77, 84, 85-\>94, 95, 121-\>120, 132, 154, 159, 177-178, 213, 225 |
| evals/riverbend\_evals/simulate.py                                                     |       31 |        4 |        4 |        1 |     86% |37, 58-59, 67 |
| services/conversation\_gateway/src/conversation\_gateway/voice/routes.py               |      167 |       24 |       24 |        1 |     86% |117-118, 120, 152-160, 240-242, 270-272, 321-328, 334-346 |
| services/conversation\_gateway/src/conversation\_gateway/stub\_llm.py                  |      358 |       37 |      218 |       28 |     86% |38, 55-\>70, 62-\>61, 84, 96-\>85, 98-\>85, 138, 145-\>139, 147-\>139, 149-\>139, 161, 168, 218, 225, 227, 398-407, 430-\>450, 508-\>512, 510-\>508, 512-\>525, 541-559, 617, 621, 646, 660, 724-737 |
| evals/riverbend\_evals/judge.py                                                        |      101 |       13 |        8 |        2 |     86% |134-144, 172, 174-175, 177-178, 257-258 |
| services/conversation\_gateway/src/conversation\_gateway/voice/fake\_speech.py         |       99 |        9 |       34 |        9 |     86% |43, 58, 77-78, 93, 106, 146, 148-\>164, 153, 165 |
| packages/riverbend\_agent/src/riverbend\_agent/policy/spoken.py                        |      203 |       19 |       66 |       13 |     87% |334-\>332, 346, 349, 356, 358-363, 370, 383, 392-393, 431-\>429, 441-442, 479-480, 513, 544 |
| evals/riverbend\_evals/report.py                                                       |       75 |        7 |       30 |        7 |     87% |23, 44, 85-\>88, 119-120, 128, 139-\>141, 142-143 |
| evals/riverbend\_evals/voice/widget.py                                                 |      121 |        9 |       40 |       10 |     87% |99-\>exit, 103-104, 110-111, 113-114, 144, 147-\>151, 159, 165, 174-\>173, 177-\>173 |
| services/scheduling\_api/src/scheduling\_api/adapters/http/auth.py                     |      144 |       10 |       46 |       11 |     89% |42, 44-\>48, 45-\>44, 50, 53, 56, 91-\>98, 106-\>112, 108-\>112, 119-120, 124-130, 186, 233 |
| packages/riverbend\_agent/src/riverbend\_agent/client/auth.py                          |       55 |        4 |       10 |        3 |     89% |46-47, 52, 83 |
| services/scheduling\_api/src/scheduling\_api/config.py                                 |       86 |        7 |       26 |        5 |     89% |25, 85, 96-97, 132-133, 149 |
| packages/riverbend\_agent/src/riverbend\_agent/client/screening.py                     |      227 |       18 |       74 |       11 |     90% |123-135, 146, 158, 172-173, 181, 232-\>exit, 252-253, 322-\>324, 324-\>326, 326-\>328, 403-\>405, 435-439 |
| services/scheduling\_api/src/scheduling\_api/adapters/http/routers/appointments.py     |      123 |        7 |       14 |        7 |     90% |77, 386, 390, 485, 488, 647, 650 |
| packages/riverbend\_agent/src/riverbend\_agent/tools/commit.py                         |      150 |       12 |       38 |        5 |     90% |100-101, 150-154, 200, 207-208, 251, 280, 366 |
| services/scheduling\_api/src/scheduling\_api/adapters/http/idempotency.py              |       75 |        6 |       16 |        3 |     90% |77, 129, 160-161, 176-177 |
| services/scheduling\_api/src/scheduling\_api/adapters/http/errors.py                   |      133 |        9 |       40 |        8 |     90% |129, 172, 175, 184, 189, 284-285, 287-288, 293-\>296 |
| packages/riverbend\_agent/src/riverbend\_agent/adk\_callbacks/metrics.py               |       57 |        3 |       26 |        3 |     90% |76, 101-102, 125-\>127 |
| services/scheduling\_api/src/scheduling\_api/adapters/http/app.py                      |       63 |        3 |       12 |        4 |     91% |55-56, 61, 63-\>exit, 72-\>75 |
| services/conversation\_gateway/src/conversation\_gateway/http/errors.py                |       55 |        4 |       10 |        2 |     91% |56-\>59, 121-122, 135-136 |
| evals/tests/test\_voice\_transcripts.py                                                |       96 |        7 |       14 |        1 |     91% |   175-181 |
| packages/riverbend\_agent/src/riverbend\_agent/voice/pipeline.py                       |      605 |       32 |      200 |       32 |     91% |85, 106-\>exit, 108-\>106, 111-113, 240-\>exit, 254-\>exit, 323-\>325, 331, 333, 338, 340, 343, 350, 371, 385-\>exit, 452, 458, 465, 475, 489, 506, 527, 545, 574, 613-\>615, 621-624, 634, 655, 735-\>742, 760-\>762, 822-\>827, 824-\>827, 862-865, 907-910 |
| packages/riverbend\_agent/src/riverbend\_agent/tools/proposals.py                      |      141 |       10 |       48 |        6 |     92% |297, 318-319, 452, 467, 477, 492-493, 497, 504 |
| evals/riverbend\_evals/cases.py                                                        |       93 |        6 |       14 |        3 |     92% |109-110, 129-130, 135-136 |
| packages/riverbend\_agent/src/riverbend\_agent/voice/history.py                        |      168 |        7 |       78 |       11 |     92% |68, 77-\>76, 78-\>77, 103-\>99, 209, 219, 284-\>283, 287, 289-\>284, 291-293 |
| evals/tests/scripted.py                                                                |       31 |        2 |        6 |        1 |     92% |     58-59 |
| services/conversation\_gateway/src/conversation\_gateway/voice/call\_session.py        |      292 |       23 |       84 |        6 |     92% |187-195, 200, 229, 234-235, 237-238, 250-\>252, 260, 319-320, 328, 338, 349-351, 405-406, 426-434 |
| services/scheduling\_api/src/scheduling\_api/adapters/persistence/repository.py        |      265 |       12 |       66 |       11 |     93% |158, 293, 431, 468, 476, 522, 576, 810-811, 863-\>866, 884-885, 923 |
| services/conversation\_gateway/src/conversation\_gateway/security/masking.py           |       79 |        4 |       10 |        2 |     93% |112-113, 128, 142 |
| packages/riverbend\_agent/src/riverbend\_agent/voice/call\_timers.py                   |      258 |       10 |       88 |       13 |     93% |132, 150, 173, 180-181, 252, 260, 335-\>338, 338-\>exit, 342, 386, 389-\>392, 396, 411-\>413, 413-\>exit |
| services/conversation\_gateway/src/conversation\_gateway/observability/logging.py      |       78 |        3 |       28 |        4 |     93% |93-\>99, 100, 102, 104 |
| packages/riverbend\_agent/src/riverbend\_agent/voice/turn\_gate.py                     |      562 |       25 |      180 |       17 |     94% |147, 194-195, 201, 222, 225-226, 323-\>325, 329-\>331, 462, 485-\>487, 543-545, 548, 551-553, 633-\>639, 829-830, 833-836, 847-848, 866-867, 906-\>880 |
| packages/riverbend\_agent/src/riverbend\_agent/voice/held\_turns.py                    |      200 |        6 |       54 |        8 |     94% |156, 169, 177, 191, 199, 237-\>239, 287, 290-\>284 |
| services/conversation\_gateway/src/conversation\_gateway/chat/service.py               |      455 |       19 |      156 |       14 |     95% |201, 230-\>234, 232-\>231, 293-294, 303-\>exit, 318, 336, 375, 576-590, 685, 734-\>726, 865-\>exit, 879-880, 983-\>992, 985-\>992, 1101, 1105-1125 |
| packages/riverbend\_agent/src/riverbend\_agent/resilience.py                           |      333 |       15 |       80 |        5 |     95% |245, 539-540, 543-\>546, 555-557, 597-599, 606-611, 624-\>627 |
| services/conversation\_gateway/src/conversation\_gateway/config.py                     |      292 |       11 |       90 |        9 |     95% |52, 220, 244, 255, 329-330, 352-356, 359, 394-395, 495-\>exit |
| services/scheduling\_api/src/scheduling\_api/adapters/http/logging.py                  |       74 |        2 |       22 |        3 |     95% |94, 174, 175-\>181 |
| packages/riverbend\_agent/src/riverbend\_agent/config.py                               |      160 |        6 |       40 |        4 |     95% |111, 126, 133-134, 207-208 |
| packages/riverbend\_agent/src/riverbend\_agent/tools/\_common.py                       |      105 |        2 |       36 |        5 |     95% |99, 191-\>193, 204-\>206, 235-\>237, 246 |
| packages/riverbend\_agent/src/riverbend\_agent/policy/outcomes.py                      |       63 |        1 |       26 |        3 |     96% |       143 |
| services/conversation\_gateway/src/conversation\_gateway/voice/runtime.py              |      128 |        3 |       22 |        3 |     96% |156-157, 223, 227-\>exit, 239-\>exit |
| services/scheduling\_api/src/scheduling\_api/application/use\_cases.py                 |      229 |        5 |       24 |        5 |     96% |318, 420, 482, 526, 582 |
| packages/riverbend\_agent/src/riverbend\_agent/client/http\_client.py                  |      219 |        6 |       70 |        5 |     96% |67, 224, 309, 335, 348, 354 |
| packages/riverbend\_agent/src/riverbend\_agent/voice/tagged\_speech.py                 |      119 |        3 |       40 |        3 |     96% |61, 82-\>74, 227-228 |
| services/conversation\_gateway/src/conversation\_gateway/http/app.py                   |      250 |        6 |       68 |        6 |     96% |112, 116, 386-\>388, 389-\>exit, 590, 604-606, 622-\>636 |
| packages/riverbend\_agent/src/riverbend\_agent/adk\_callbacks/before\_agent.py         |       45 |        1 |       10 |        1 |     96% |        36 |
| services/scheduling\_api/src/scheduling\_api/adapters/catalog/seed\_catalog.py         |       50 |        1 |        8 |        1 |     97% |       131 |
| services/conversation\_gateway/src/conversation\_gateway/main.py                       |       26 |        0 |        4 |        1 |     97% |   30-\>32 |
| packages/riverbend\_agent/src/riverbend\_agent/policy/screening.py                     |      106 |        2 |       30 |        2 |     97% |  296, 316 |
| services/conversation\_gateway/src/conversation\_gateway/purge.py                      |       32 |        0 |        2 |        1 |     97% |   66-\>68 |
| packages/riverbend\_agent/src/riverbend\_agent/voice/phrase\_bank.py                   |      243 |        5 |       68 |        4 |     97% |51, 159-\>153, 246-247, 249-250 |
| services/conversation\_gateway/src/conversation\_gateway/persistence/session\_store.py |       63 |        0 |        8 |        2 |     97% |161-\>exit, 172-\>exit |
| packages/riverbend\_agent/src/riverbend\_agent/adk\_callbacks/audit.py                 |       57 |        1 |       18 |        1 |     97% |        72 |
| services/conversation\_gateway/src/conversation\_gateway/degraded.py                   |       55 |        1 |       20 |        1 |     97% |        79 |
| packages/riverbend\_agent/src/riverbend\_agent/pending.py                              |      138 |        2 |       14 |        2 |     97% |  174, 182 |
| services/scheduling\_api/src/scheduling\_api/adapters/persistence/in\_memory.py        |      207 |        2 |       60 |        4 |     98% |231, 278, 548-\>551, 595-\>602 |
| packages/riverbend\_agent/src/riverbend\_agent/voice/callbacks.py                      |       42 |        0 |        4 |        1 |     98% |   70-\>74 |
| packages/riverbend\_agent/src/riverbend\_agent/policy/voice\_turns.py                  |      194 |        3 |       50 |        2 |     98% |200-201, 266 |
| packages/riverbend\_agent/src/riverbend\_agent/state.py                                |      331 |        2 |       84 |        5 |     98% |52, 256, 484-\>exit, 614-\>616, 616-\>618 |
| packages/riverbend\_agent/src/riverbend\_agent/agent.py                                |      100 |        1 |       20 |        1 |     98% |       126 |
| evals/riverbend\_evals/voice/transcripts.py                                            |       96 |        0 |       26 |        2 |     98% |201-\>203, 203-\>200 |
| services/conversation\_gateway/src/conversation\_gateway/voice/protocol.py             |      148 |        2 |       50 |        1 |     98% |   107-108 |
| packages/riverbend\_agent/src/riverbend\_agent/policy/time\_detector.py                |       53 |        0 |       16 |        1 |     99% |   83-\>79 |
| packages/riverbend\_agent/src/riverbend\_agent/voice/latency.py                        |       69 |        0 |       10 |        1 |     99% | 74-\>exit |
| evals/tests/test\_harness\_and\_checks.py                                              |      187 |        1 |        6 |        1 |     99% |       125 |
| services/conversation\_gateway/src/conversation\_gateway/persistence/session\_lock.py  |       89 |        0 |       16 |        1 |     99% |231-\>exit |
| packages/riverbend\_agent/src/riverbend\_agent/adk\_callbacks/before\_tool.py          |      128 |        0 |       46 |        1 |     99% | 201-\>203 |
| **TOTAL**                                                                              | **16244** | **1118** | **4090** |  **443** | **91%** |           |

102 files skipped due to complete coverage.
