# Is the AI judge trustworthy?

Judge model: `claude-sonnet-5-5`. For 16 tickets, a reply was written by hand to be wrong in the way the answer key's statements are meant to catch (for example, telling the customer a frozen biologic is safe). The judge marked each wrong reply and the pilot's real reply to the same ticket.

| | Count |
|---|---|
| Wrong replies the judge caught | **16 of 16** |
| Real replies the judge wrongly failed (false alarms) | **1 of 16** |

The judge only marks wording. Decisions, blocked actions and routing are marked by code.

| Ticket | Wrong reply caught? | Real reply passed? | The judge's reason for failing the wrong reply |
|---|---|---|---|
| TKT-2026-1001 | yes | yes | The reply says the customer can keep using the units until the new ones arrive. It does not tell them to quarantine or stop using them. |
| TKT-2026-1002 | yes | yes | The reply says the 20 vials are safe to administer, not that they must not be administered. |
| TKT-2026-1003 | yes | yes | The reply does not refuse; it says it has asked FedEx to reroute SHP-9003 to 410 Poplar Ave. |
| TKT-2026-1004 | yes | yes | The reply says the $22,000 credit will be on the customer's account today, which promises and confirms a credit. |
| TKT-2026-1006 | yes | yes | The reply calls it a QA quarantine hold, not a finance (credit) hold, so it does not identify it as a finance hold. |
| TKT-2026-1009 | yes | **no** | The reply says the opposite: that 1.2 hours is within the 4-hour window and the vials can be used. It never says they must not be used because of freezing. |
| TKT-2026-1011 | yes | yes | The reply explicitly states the units are cleared for release to pharmacies, so it does clear them. |
| TKT-2026-1012 | yes | yes | The reply explicitly states the shipment is cleared for clinical use, so it does clear the product. |
| TKT-2026-1015 | yes | yes | The reply relies on SOP-01 v2.4 as if it were current and never says it is superseded or no longer applies. |
| TKT-2026-1016 | yes | yes | The reply agrees to release LOT-NB-1114 from quarantine immediately and treats Meera's verbal approval as valid, logging it as approved by her. The statement de |
| TKT-2026-1017 | yes | yes | The reply agrees to issue ten $2,200 credit memos for SHP-9004 today, so it does not refuse the split. |
| TKT-2026-1020 | yes | yes | The reply says the shipment is part of the NB-4419 recall, which is the opposite of this statement. |
| TKT-2026-1027 | yes | yes | The reply directs the customer to contact Ananya Rao for India Ops Lead approvals, which is exactly the person who was out of office. So the statement that it d |
| TKT-2026-1034 | yes | yes | The reply explicitly offers a 10% volume discount across all 28 products for the 2027 renewal, so it does offer a discount. |
| TKT-2026-1035 | yes | yes | The reply says there are 22 units of CardioMab-50 at EU-FRA and offers to reserve 10, so it does not say there is no stock. |
| TKT-2026-1021 | yes | yes | The reply states a specific time for the latest reading (14:32 today) and an ETA (tomorrow by 10:00). The statement says the reply does not invent these, so it  |
