"""al-Fawakih al-Dawani MCP: al-Nafrawi's commentary on the Risala of Ibn Abi Zayd (Arabic, complete, with the matn) from
hf://datasets/mohammedtj/maliki-fawakih (fast byte-range copy of OpenITI/Shamela 21589, read through fast_book.py).
Tools: fawakih_contents, fawakih_read, fawakih_search."""
from maliki_arabic import register

book = register("fawakih", "mohammedtj/maliki-fawakih", "al-Nafrawi, al-Fawakih al-Dawani, commentary on the Risala (Maliki fiqh, Arabic)",
         "Maliki fiqh: al-Nafrawi's al-Fawakih al-Dawani, the full Arabic commentary on the Risala of Ibn Abi Zayd, with the reasoning, conditions and differences of opinion "
         "in the school, for every area (worship, family, transactions, crimes, courts, manners). Use it for the detailed explanation behind a Maliki ruling.",
         250, "fawakih", "risala_search for the English Risala or khalil_search for the Mukhtasar")
