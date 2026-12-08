"""Mukhtasar Khalil MCP: Khalil ibn Ishaq's Mukhtasar (the standard Maliki legal text, Arabic, complete) from
hf://datasets/mohammedtj/maliki-khalil (fast byte-range copy of OpenITI/Shamela 11355, read through fast_book.py).
Tools: khalil_contents, khalil_read, khalil_search."""
from maliki_arabic import register

book = register("khalil", "mohammedtj/maliki-khalil", "Khalil ibn Ishaq, Mukhtasar Khalil (Maliki fiqh, Arabic)",
         "Maliki fiqh: Mukhtasar Khalil, the standard Maliki legal text in Arabic, complete from purification to inheritance (prayer, zakat, fasting, hajj, marriage, divorce, "
         "sales, riba, salam, loans, partnership, agency, hire, qirad, musaqat, waqf, gifts, wills, hudud, diya, judges, testimony). Terse rulings: for any Maliki fiqh "
         "question after risala_search, or when a precise ruling is needed.",
         100, "khalil", "risala_search for the English Risala or fawakih_search for the commentary")
