Read the saved workflow and the request. State the intended result to yourself, then cut the work where each part can be checked independently. For this local workflow choose two pieces that can both start now and return text. Give each a distinct ID, a public brief with the needed source material, and empty lists for waits_on and may_write.

For each piece write a private check before dispatch. Specify the starting evidence, the result you require and how you will verify it. Keep that check, its expected values and the other piece's material out of the worker brief. Save both pieces using save_plan. In your next response call delegate_task once for each ID, together, before reading either result.

Read each return against its own original source and private check. Call check_piece for each, citing the evidence you actually checked. Mark an unmet check failed. After both pass, write one answer addressing the original request and preserving the supporting evidence.
