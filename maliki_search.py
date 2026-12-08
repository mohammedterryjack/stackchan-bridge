"""Shared search helpers for the Maliki fiqh books (Risala in English and Arabic, Mukhtasar Khalil, al-Fawakih al-Dawani).

A query becomes groups of word patterns (one group per concept: the word, its inflections and known synonyms; English
topic words are mapped to Arabic for the Arabic books). Rows are ranked by how many concepts they hold, then BM25 with a
bonus when the section title holds the concept. Word patterns are matched against the book's word list in RAM
(fast_book.FastBook.find), so a search is one round of postings reads plus one round of text reads."""
from __future__ import annotations

import math
import re

_DIAC = "[\u064B-\u0652\u0670\u0640]"
_FROM, _TO = "أإآٱىةؤئ", "اااايهوي"
def norm_ar(s: str) -> str:
    return re.sub(_DIAC, "", s).translate(str.maketrans(_FROM, _TO))


AR_RE = re.compile(r"[\u0621-\u064A]")
AR_STOP = {norm_ar(w) for w in ("في", "من", "على", "إلى", "عن", "ما", "هل", "أن", "إن", "أو", "ثم", "هذا", "هذه", "التي", "الذي", "كان", "بين", "حكم", "كيف", "ماذا")}
STOP = set("""a an the and or of on in at to for from with without by about as is are was were be been am do does did not no
what when where which who whom whose why how if then than that this these those there here it its i me my we our you your he she
they them his her their can could should would may might must shall will ruling rule rules law laws islamic islam maliki malikis
fiqh according say says said tell give find search please book risala what's whats any some all also very much many more most""".split())


def is_arabic(q: str) -> bool:
    return bool(AR_RE.search(q))


# ---------------------------------------------------------------- English -> Arabic topic words (for the Arabic books)
_EN_AR_RAW = {
    # purification
    "purification": "طهارة", "purity": "طهارة", "ablution": "وضوء", "wudu": "وضوء", "ghusl": "غسل", "bath": "غسل", "tayammum": "تيمم",
    "dry ablution": "تيمم", "impure": "نجاسة", "impurity": "نجاسة", "najasa": "نجاسة", "najis": "نجس", "menstruation": "حيض", "period": "حيض",
    "menses": "حيض", "haid": "حيض", "postnatal": "نفاس", "nifas": "نفاس", "lochia": "نفاس", "istihada": "استحاضة", "toilet": "استنجاء",
    "lavatory": "استنجاء", "istinja": "استنجاء", "water": "ماء", "leather socks": "خف", "socks": "خف", "khuff": "خف", "wiping": "مسح",
    # prayer
    "prayer": "صلاة", "prayers": "صلاة صلوات", "salat": "صلاة", "salah": "صلاة", "adhan": "اذان", "call to prayer": "اذان", "iqama": "اقامة",
    "imam": "امام", "congregation": "جماعة", "friday": "جمعة", "jumua": "جمعة", "jumuah": "جمعة", "sermon": "خطبة", "khutba": "خطبة",
    "travel": "سفر", "travelling": "سفر", "traveling": "سفر", "traveller": "مسافر", "traveler": "مسافر", "journey": "سفر", "shorten": "قصر",
    "shortening": "قصر", "qasr": "قصر", "combine": "جمع", "combining": "جمع", "joining": "جمع", "join": "جمع", "witr": "وتر",
    "forgetfulness": "سهو", "sahw": "سهو", "prostration": "سجود", "sujud": "سجود", "qibla": "قبلة", "direction": "قبلة", "eclipse": "كسوف خسوف",
    "rain prayer": "استسقاء", "eid": "عيد", "fear prayer": "خوف", "sick": "مريض", "illness": "مرض", "missed prayer": "فائتة", "make up": "قضاء",
    "makeup": "قضاء", "rakat": "ركعة", "sunna": "سنة", "fard": "فرض", "obligatory": "واجب فرض", "recommended": "مندوب", "disliked": "مكروه",
    "forbidden": "حرام", "haram": "حرام", "permissible": "جائز", "halal": "حلال", "tahajjud": "قيام", "night prayer": "قيام", "taraweeh": "تراويح",
    "tarawih": "تراويح", "times": "اوقات", "time of prayer": "اوقات",
    # funerals
    "funeral": "جنازة", "janaza": "جنازة", "dead": "ميت", "deceased": "ميت", "burial": "دفن", "shroud": "كفن", "washing the dead": "غسل ميت",
    "death": "موت", "grave": "قبر", "child": "طفل", "mourning": "احداد",
    # zakat
    "zakat": "زكاة", "zakah": "زكاة", "alms": "زكاة صدقة", "charity": "صدقة", "sadaqa": "صدقة", "nisab": "نصاب", "threshold": "نصاب", "gold": "ذهب",
    "silver": "فضة", "money": "نقد عين", "cash": "نقد عين", "currency": "نقد", "livestock": "ماشية انعام", "camels": "ابل", "camel": "ابل", "cattle": "بقر",
    "cows": "بقر", "cow": "بقر", "sheep": "غنم", "goats": "غنم معز", "crops": "حرث زرع", "grain": "حب", "harvest": "حرث", "fruit": "ثمر", "trade goods": "عروض",
    "merchandise": "عروض تجارة", "business": "تجارة", "treasure": "ركاز", "mines": "معدن", "zakat al-fitr": "فطر", "fitr": "فطر", "fitra": "فطرة",
    "poor": "فقير", "needy": "مسكين", "debt": "دين", "debts": "دين", "year": "حول", "hawl": "حول", "jewellery": "حلي", "jewelry": "حلي",
    # fasting
    "fasting": "صيام", "fast": "صيام صوم", "ramadan": "رمضان", "siyam": "صيام", "itikaf": "اعتكاف", "retreat": "اعتكاف", "expiation": "كفارة",
    "kaffara": "كفارة", "fidya": "فدية", "breaking fast": "فطر", "suhur": "سحور", "moon": "هلال", "crescent": "هلال", "intention": "نية", "niyya": "نية",
    # hajj
    "hajj": "حج", "pilgrimage": "حج", "umra": "عمرة", "umrah": "عمرة", "ihram": "احرام", "tawaf": "طواف", "sai": "سعي", "arafa": "عرفة", "arafat": "عرفة",
    "mina": "منى", "sacrificial animal": "هدي", "hady": "هدي", "tamattu": "تمتع", "qiran": "قران", "ifrad": "افراد", "stoning": "رمي", "jamra": "جمرة",
    "miqat": "ميقات", "makkah": "مكة", "mecca": "مكة", "medina": "مدينة", "kaaba": "كعبة", "hady offering": "هدي",
    # oaths, food, slaughter
    "oath": "يمين", "oaths": "يمين ايمان", "vow": "نذر", "vows": "نذر", "swear": "حلف", "yamin": "يمين", "nadhr": "نذر", "slaughter": "ذكاة ذبح",
    "slaughtering": "ذكاة ذبح", "dhabh": "ذبح", "hunting": "صيد", "hunt": "صيد", "game": "صيد", "sacrifice": "اضحية", "udhiya": "اضحية", "aqiqa": "عقيقة",
    "circumcision": "ختان", "food": "طعام", "eating": "طعام اكل", "drink": "شراب", "drinking": "شراب شرب", "wine": "خمر", "alcohol": "خمر", "intoxicant": "مسكر",
    "meat": "لحم", "pork": "خنزير", "carrion": "ميتة", "dead animal": "ميتة", "dog": "كلب", "dogs": "كلب",
    # marriage and family
    "marriage": "نكاح", "nikah": "نكاح", "marry": "نكاح", "wife": "زوجة", "husband": "زوج", "guardian": "ولي", "wali": "ولي", "dowry": "صداق",
    "dower": "صداق", "mahr": "صداق", "bride": "زوجة", "bridegroom": "زوج", "engagement": "خطبة", "proposal": "خطبة", "witnesses to marriage": "شهود",
    "divorce": "طلاق", "talaq": "طلاق", "repudiation": "طلاق", "khul": "خلع", "khula": "خلع", "revocable": "رجعي", "irrevocable": "بائن", "return": "رجعة",
    "raja": "رجعة", "ila": "ايلاء", "zihar": "ظهار", "dhihar": "ظهار", "lian": "لعان", "cursing": "لعان", "waiting period": "عدة", "iddah": "عدة",
    "idda": "عدة", "waiting": "عدة", "istibra": "استبراء", "maintenance": "نفقة", "nafaqa": "نفقة", "alimony": "نفقة", "support": "نفقة",
    "custody": "حضانة", "hadana": "حضانة", "nursing": "رضاع", "suckling": "رضاع", "breastfeeding": "رضاع", "wet nurse": "رضاع", "milk kinship": "رضاع",
    "widow": "ارملة وفاة", "missing husband": "مفقود", "missing": "مفقود", "annulment": "فسخ", "defect": "عيب", "slave": "رقيق عبد", "slavegirl": "امة",
    "concubine": "سرية", "freeing": "عتق", "manumission": "عتق", "emancipation": "عتق", "mukataba": "كتابة", "tadbir": "تدبير", "umm walad": "ام ولد",
    "patronage": "ولاء", "wala": "ولاء", "paternity": "نسب", "lineage": "نسب", "child of adultery": "زنا", "orphan": "يتيم",
    # trade, finance, property
    "sale": "بيع", "sales": "بيع بيوع", "selling": "بيع", "buying": "شراء", "trade": "بيع تجارة", "contract": "عقد", "transaction": "معاملة", "transactions": "معاملات",
    "usury": "ربا", "interest": "ربا", "riba": "ربا", "salam": "سلم", "forward sale": "سلم", "advance payment": "سلم", "loan": "قرض", "qard": "قرض",
    "lending": "قرض", "borrowing": "عارية قرض", "pledge": "رهن", "mortgage": "رهن", "collateral": "رهن", "rahn": "رهن", "transfer of debt": "حوالة",
    "hawala": "حوالة", "guarantee": "ضمان", "surety": "ضمان كفالة", "guarantor": "ضمين", "kafala": "كفالة", "daman": "ضمان", "settlement": "صلح",
    "reconciliation": "صلح", "sulh": "صلح", "partnership": "شركة", "shirka": "شركة", "partner": "شريك", "agency": "وكالة", "agent": "وكيل", "wakala": "وكالة",
    "proxy": "وكالة", "lease": "اجارة كراء", "hire": "اجارة كراء", "rent": "كراء اجارة", "renting": "كراء", "ijara": "اجارة", "wages": "اجرة", "employment": "اجارة",
    "reward contract": "جعل", "jual": "جعل", "mudaraba": "قراض", "qirad": "قراض", "profit sharing": "قراض", "silent partnership": "قراض", "sharecropping": "مزارعة مساقاة",
    "musaqat": "مساقاة", "irrigation": "مساقاة", "orchard": "مساقاة", "planting": "مغارسة", "dead land": "موات", "reclaiming land": "احياء موات",
    "waqf": "وقف حبس", "endowment": "وقف حبس", "habs": "حبس", "hubus": "حبس", "gift": "هبة", "hiba": "هبة", "donation": "هبة", "bequest": "وصية",
    "will": "وصية", "testament": "وصية", "executor": "وصي", "wasiya": "وصية", "lost property": "لقطة", "found": "لقطة", "luqata": "لقطة", "foundling": "لقيط",
    "usurpation": "غصب", "ghasb": "غصب", "seizure": "غصب", "pre-emption": "شفعة", "preemption": "شفعة", "shufa": "شفعة", "partition": "قسمة",
    "division": "قسمة", "deposit": "وديعة", "trust": "وديعة امانة", "wadia": "وديعة", "admission": "اقرار", "acknowledgement": "اقرار", "iqrar": "اقرار",
    "bankruptcy": "تفليس فلس", "insolvency": "تفليس فلس", "insolvent": "مفلس", "interdiction": "حجر", "incompetent": "سفيه", "minor": "صبي صغير", "guardianship": "ولاية",
    "price": "ثمن", "defect in goods": "عيب", "option": "خيار", "return goods": "رد", "fraud": "غش غرر", "deception": "غش", "gharar": "غرر", "uncertainty": "غرر",
    "gambling": "قمار", "bribe": "رشوة", "monopoly": "احتكار", "hoarding": "احتكار", "weights": "وزن", "measure": "كيل", "currency exchange": "صرف", "exchange of money": "صرف",
    "murabaha": "مرابحة", "credit": "اجل", "deferred": "اجل", "instalment": "اجل", "cash sale": "نقد", "sale of debt": "دين", "bay": "بيع",
    # inheritance
    "inheritance": "ميراث ارث فرائض", "inherit": "ارث", "heir": "وارث", "heirs": "وارث ورثة", "shares": "فرض فرائض", "share": "فرض نصيب", "faraid": "فرائض",
    "estate": "تركة", "legacy": "تركة", "daughter": "بنت", "daughters": "بنت بنات", "son": "ابن", "sons": "ابن بنون", "father": "اب", "mother": "ام", "grandfather": "جد",
    "grandmother": "جدة", "sister": "اخت", "sisters": "اخت اخوات", "brother": "اخ", "brothers": "اخ اخوة", "uncle": "عم", "nephew": "ابن اخ", "residuary": "عصبة",
    "asaba": "عصبة", "awl": "عول", "half": "نصف", "quarter": "ربع", "eighth": "ثمن", "third": "ثلث", "two thirds": "ثلثان", "sixth": "سدس", "grandchildren": "ابن ابن",
    "kalala": "كلالة", "dhu al-arham": "ذوي الارحام", "hermaphrodite": "خنثى", "unborn child": "حمل", "pregnant": "حامل", "pregnancy": "حمل",
    # crimes and punishments
    "hudud": "حدود حد", "hadd": "حد", "punishment": "عقوبة حد", "crime": "جناية", "crimes": "جنايات", "jinayat": "جنايات", "murder": "قتل", "homicide": "قتل",
    "killing": "قتل", "manslaughter": "خطا", "unintentional": "خطا", "intentional": "عمد", "retaliation": "قصاص", "qisas": "قصاص", "diya": "دية",
    "blood money": "دية", "bloodwit": "دية", "wound": "جرح", "wounds": "جراح جرح", "injury": "جراحة", "limb": "عضو", "qasama": "قسامة", "adultery": "زنا",
    "fornication": "زنا", "zina": "زنا", "stoning punishment": "رجم", "lashes": "جلد", "flogging": "جلد", "false accusation": "قذف", "slander": "قذف", "qadhf": "قذف",
    "theft": "سرقة", "steal": "سرقة", "stealing": "سرقة", "thief": "سارق", "hand cutting": "قطع", "highway robbery": "حرابة", "brigandage": "حرابة", "hirabah": "حرابة",
    "apostasy": "ردة", "apostate": "مرتد", "riddah": "ردة", "rebellion": "بغي", "rebels": "بغاة", "drunkenness": "سكر", "intoxication": "سكر", "blasphemy": "سب",
    "tazir": "تعزير", "discretionary": "تعزير", "jihad": "جهاد", "war": "حرب", "prisoners": "اسير اسرى", "booty": "غنيمة", "spoils": "غنيمة", "jizya": "جزية",
    "dhimmi": "ذمي", "treaty": "عهد امان", "safe conduct": "امان",
    # courts
    "judge": "قاضي قاض قضاء اقضيه", "qadi": "قاضي قاض قضاء اقضيه", "judges": "قاضي قاض اقضيه", "judgeship": "قضاء اقضيه", "court": "قضاء اقضيه", "courts": "قضاء اقضيه", "judgement": "قضاء حكم", "judgment": "قضاء حكم", "ruling of judge": "حكم", "testimony": "شهادة",
    "witness": "شاهد شهادة", "witnesses": "شهود شهادة", "evidence": "بينة", "proof": "بينة", "claim": "دعوى", "claims": "دعوى", "plaintiff": "مدعي", "defendant": "مدعى عليه",
    "oath of denial": "يمين انكار", "denial": "انكار", "lawsuit": "دعوى", "dispute": "خصومة", "litigation": "دعوى", "lawyer": "وكيل", "record": "كتابة", "writing": "كتابة", "contested": "تنازع",
    # manners and general
    "manners": "ادب آداب", "etiquette": "ادب", "adab": "ادب", "greeting": "سلام", "greetings": "سلام", "salam": "سلام", "asking permission": "استئذان", "permission": "استئذان",
    "speech": "كلام", "supplication": "دعاء", "dua": "دعاء", "dhikr": "ذكر", "recitation": "قراءة", "quran": "قرآن", "dream": "رؤيا", "dreams": "رؤيا", "yawning": "تثاؤب",
    "sneezing": "عطاس", "backgammon": "نرد", "chess": "شطرنج", "games": "لعب", "play": "لعب", "racing": "سبق", "horse racing": "سبق", "archery": "رمي", "medicine": "علاج",
    "treatment": "تداوي علاج", "charms": "رقى", "omens": "طيرة", "evil eye": "عين", "astrology": "نجوم", "stars": "نجوم", "castration": "خصاء", "branding": "وسم",
    "clothing": "لباس", "dress": "لباس", "silk": "حرير", "private parts": "عورة", "awra": "عورة", "nakedness": "عورة", "hair": "شعر", "beard": "لحية", "nails": "اظفار",
    "perfume": "طيب", "gold ring": "خاتم", "images": "تصاوير", "pictures": "تصاوير", "statues": "تماثيل", "music": "غناء معازف", "singing": "غناء", "poetry": "شعر",
    "backbiting": "غيبة", "lying": "كذب", "promise": "وعد", "neighbour": "جار", "neighbor": "جار", "parents": "والدين", "kindness": "بر", "ties of kinship": "صلة رحم",
    "belief": "ايمان", "creed": "عقيدة", "faith": "ايمان", "tawhid": "توحيد", "angels": "ملائكة", "resurrection": "بعث", "paradise": "جنة", "hell": "نار", "fate": "قدر",
    "qadar": "قدر", "innovation": "بدعة", "companions": "صحابة", "caliph": "خليفة", "ruler": "امام", "obedience": "طاعة", "knowledge": "علم", "ijma": "اجماع",
    "consensus": "اجماع", "madhhab": "مذهب", "sunnah": "سنة", "hadith": "حديث", "analogy": "قياس", "qiyas": "قياس", "custom": "عرف", "urf": "عرف",
}
EN_AR: dict[str, list[str]] = {k: [norm_ar(x) for x in v.split()] for k, v in _EN_AR_RAW.items()}

# ---------------------------------------------------------------- English synonyms (the Risala's own wording)
_SYN_RAW = {
    "waiting period": "idda istibra wait", "iddah": "idda", "idda": "idda", "ablution": "wudu", "wudu": "wudu ablution", "combine": "join joined joining combine",
    "combining": "join joined joining combine", "joining": "join joined joining combine", "shorten": "shorten shortened shortening", "shortening": "shorten shortened",
    "menstruation": "menstruation menses haid hayd blood", "period": "menstruation idda", "periods": "menstruation", "interest": "usury interest riba",
    "riba": "usury", "usury": "usury riba interest", "alms": "zakat sadaqa", "charity": "sadaqa zakat", "pilgrimage": "hajj umra", "dowry": "dower sadaq sadaqa",
    "mahr": "dower sadaq", "dower": "dower sadaq", "adultery": "zina fornication adultery", "fornication": "zina fornication", "zina": "zina fornication adultery",
    "murder": "homicide killing retaliation diya", "homicide": "homicide killing retaliation diya", "killing": "homicide killing retaliation diya", "blood money": "diya blood",
    "diya": "diya blood", "theft": "theft steal stolen hand", "stealing": "theft steal stolen", "thief": "theft steal stolen", "alcohol": "wine intoxicant drink", "wine": "wine intoxicant drink",
    "partnership": "partnership partner shirka", "partner": "partnership partner", "rent": "rent hire lease", "renting": "rent hire lease", "hire": "hire rent lease", "lease": "hire rent lease",
    "will": "bequest bequests", "bequest": "bequest bequests", "bequests": "bequest", "gift": "gift gifts hiba", "gifts": "gift gifts", "endowment": "waqf hubus habs",
    "waqf": "waqf hubus habs", "habs": "waqf hubus habs", "witness": "witness witnesses testimony", "witnesses": "witness witnesses testimony", "judge": "judge qadi judgement",
    "oath": "oath oaths", "vow": "vow vows", "pre-emption": "shuf", "preemption": "shuf", "shufa": "shuf", "loan": "loan loans debt qard", "borrow": "loan loan debt", "borrowing": "loan debt",
    "debt": "debt debts loan", "mortgage": "pledge", "collateral": "pledge", "pawn": "pledge", "guarantee": "guarantee surety", "surety": "guarantee surety", "qirad": "qirad",
    "mudaraba": "qirad", "silent": "qirad", "sharecropping": "sharecropping watering", "musaqat": "watering sharecropping", "irrigation": "watering", "agency": "agent proxy",
    "agent": "agent proxy", "wakala": "agent proxy", "lost": "lost found", "found": "found lost", "foundling": "found foundling", "bankruptcy": "bankruptcy insolvency",
    "insolvency": "bankruptcy insolvency", "inheritance": "inheritance inherit heirs share shares", "inherit": "inherit inheritance heirs", "heirs": "heirs inherit inheritance",
    "heir": "heirs inherit", "shares": "share shares heirs inheritance", "share": "share shares heirs", "faraid": "inheritance heirs share", "daughter": "daughter daughters",
    "sister": "sister sisters", "brother": "brother brothers", "nursing": "nursing suckling milk", "breastfeeding": "nursing suckling milk", "suckling": "suckling nursing milk",
    "custody": "custody", "maintenance": "maintenance", "support": "maintenance", "greeting": "greeting greetings salam", "greetings": "greeting greetings", "manners": "manners etiquette",
    "dua": "supplication", "supplication": "supplication", "dream": "dream dreams", "dreams": "dream dreams", "travel": "travel travelling traveller journey", "traveling": "travel travelling traveller journey",
    "travelling": "travel travelling traveller journey", "traveller": "traveller travel travelling journey", "traveler": "traveller travel journey", "journey": "journey travel travelling traveller",
    "livestock": "camels cattle sheep goats livestock", "camels": "camels camel", "cows": "cattle cow", "cow": "cattle cow", "cattle": "cattle cow", "sheep": "sheep goats", "goats": "goats sheep",
    "gold": "gold dinars dinar", "silver": "silver dirhams dirham", "nisab": "nisab", "threshold": "nisab", "toilet": "lavatory istinja", "lavatory": "lavatory istinja",
    "socks": "socks leather", "khuffs": "socks leather", "slaughter": "slaughter slaughtering", "hunting": "hunting hunt game", "sacrifice": "sacrifice sacrifices", "sacrifices": "sacrifice sacrifices",
    "divorce": "divorce divorced repudiation", "divorced": "divorce divorced", "khula": "khul", "khul": "khul", "wife": "wife wives", "husband": "husband", "guardian": "guardian",
    "child": "child children", "children": "child children", "minor": "minor child", "slave": "slave slaves", "slaves": "slave slaves", "freeing": "freeing emancipation manumission",
    "wet nurse": "nursing suckling", "apostasy": "apostasy apostate", "blasphemy": "abuse blasphemy", "wounds": "wounds wound", "injuries": "wounds wound",
    "forgetfulness": "forgetfulness forgot forget", "prostration": "prostration prostrate", "intention": "intention", "fasting": "fast fasting", "fast": "fasting fast",
    "funeral": "funeral", "burial": "burial buried grave", "dead": "dead deceased", "washing": "washing wash", "bathing": "ghusl washing", "bath": "ghusl",
    "slander": "slander qadhf accusation", "accusation": "slander accusation", "alcohol drinking": "wine intoxicant",
}
SYN_EN: dict[str, list[str]] = {k: v.split() for k, v in _SYN_RAW.items()}


class Group:
    """One concept of a query: word patterns for the word list, and a regex that finds it in a title or a snippet."""

    def __init__(self, label: str, patterns: list[str], text_rx: re.Pattern, flags: int):
        self.label, self.patterns, self.text_rx, self.flags = label, patterns, text_rx, flags


# ---------------------------------------------------------------- English
def _stem(w: str) -> str:
    if len(w) <= 4:
        return w
    for suf in ("ies", "ing", "ed", "es", "s", "ly", "al"):
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            w = w[: -len(suf)]
            break
    if len(w) >= 5 and w[-1] == w[-2] and w[-1] not in "aeiouls":
        w = w[:-1]
    if len(w) >= 5 and w.endswith("e"):
        w = w[:-1]
    return w


def _en_pattern(word: str) -> str:
    st = _stem(word)
    if len(st) >= 5:
        return rf"^{re.escape(st)}[a-z0-9]{{0,5}}$"
    base = st[:-1] if st.endswith("e") and len(st) > 3 else st
    return rf"^{re.escape(base)}(?:e|s|es|d|ed|ing|er|ers)?$"


def _en_title_rx(words: list[str]) -> re.Pattern:
    alts = []
    for w in words:
        st = _stem(w)
        base = st[:-1] if st.endswith("e") and len(st) > 3 else st
        alts.append(rf"\b{re.escape(st)}[a-z]{{0,5}}\b" if len(st) >= 5 else rf"\b{re.escape(base)}(?:e|s|es|d|ed|ing|er|ers)?\b")
    return re.compile("|".join(alts), re.I)


def en_groups(query: str) -> list[Group]:
    q = re.sub(r"[^a-z0-9' -]", " ", query.lower()).replace("'", "")
    words = [w for w in re.findall(r"[a-z0-9]+", q) if w not in STOP]
    groups, used = [], set()
    for phrase in sorted((k for k in SYN_EN if " " in k or "-" in k), key=len, reverse=True):
        if re.search(rf"\b{re.escape(phrase.replace('-', ' '))}\b", q.replace("-", " ")):
            extra = SYN_EN[phrase]
            groups.append(Group(phrase, list(dict.fromkeys(_en_pattern(w) for w in extra)), _en_title_rx(extra), re.M | re.A))
            used.update(phrase.replace("-", " ").split())
    for w in dict.fromkeys(words):
        if w in used:
            continue
        ws = list(dict.fromkeys([w] + SYN_EN.get(w, [])))
        groups.append(Group(w, list(dict.fromkeys(_en_pattern(x) for x in ws)), _en_title_rx(ws), re.M | re.A))
    return groups


# ---------------------------------------------------------------- Arabic
_PREF = r"[وفبلك]?(?:ال)?"


def _ar_core(w: str) -> str:
    w = norm_ar(w)
    if re.match(r"^[وفبلك]?ال", w) and len(w) > 4:
        w = re.sub(r"^[وفبلك]?ال", "", w)
    if w.endswith("ه") and len(w) > 3:
        w = w[:-1]
    return w


def _ar_pattern(w: str) -> str:
    c = re.escape(_ar_core(w))
    return rf"^{_PREF}{c}[هتاينوم]{{0,3}}$"


def _ar_text_rx(ws: list[str]) -> re.Pattern:
    return re.compile("|".join(rf"(?<![\u0621-\u064A]){_PREF}{re.escape(_ar_core(w))}[هتاينوم]{{0,3}}(?![\u0621-\u064A])" for w in ws))


def ar_groups(query: str) -> tuple[list[Group], list[str]]:
    """(groups, ignored English words). Arabic words as typed; English topic words mapped through EN_AR."""
    q = norm_ar(query)
    groups, ignored = [], []
    low = re.sub(r"[^a-z0-9' -]", " ", query.lower()).replace("'", "")
    flat = low.replace("-", " ")
    for phrase in sorted((k for k in EN_AR if " " in k or "-" in k), key=len, reverse=True):
        if re.search(rf"\b{re.escape(phrase.replace('-', ' '))}\b", flat):
            groups.append(Group(phrase, [_ar_pattern(a) for a in EN_AR[phrase]], _ar_text_rx(EN_AR[phrase]), re.M))
            for w in phrase.split():
                flat = re.sub(rf"\b{re.escape(w)}\b", " ", flat, count=1)
    for w in dict.fromkeys(re.findall(r"[a-z0-9]+", flat)):
        if w in STOP:
            continue
        if w in EN_AR:
            groups.append(Group(w, [_ar_pattern(a) for a in EN_AR[w]], _ar_text_rx(EN_AR[w]), re.M))
        elif w.rstrip("s") in EN_AR:
            k = w.rstrip("s")
            groups.append(Group(w, [_ar_pattern(a) for a in EN_AR[k]], _ar_text_rx(EN_AR[k]), re.M))
        else:
            ignored.append(w)
    for w in dict.fromkeys(re.findall(r"[\u0621-\u064A]+", q)):
        if len(w) >= 2 and w not in AR_STOP:
            groups.append(Group(w, [_ar_pattern(w)], _ar_text_rx([w]), re.M))
    return groups, ignored


# ---------------------------------------------------------------- ranking
def rank(fb, field: str, groups: list[Group], meta: dict[int, tuple], dl_of, titles: dict[int, str], dl: float, limit: int,
         section_of, babs: dict[int, str] | None = None) -> tuple[list[int], list[int], dict]:
    """Rank the rows in meta (r -> tuple) for the groups. Returns (top rows, matched-group count per top row, texts-not-read).
    Best part per section (section_of(r)) only."""
    pats = [(i, p) for i, g in enumerate(groups) for p in g.patterns]
    flags = groups[0].flags
    res = fb.find(field, [p for _, p in pats], dl, flags)
    hits: list[dict[int, int]] = [dict() for _ in groups]
    unreadable = []
    for (i, p), h in zip(pats, res):
        if h is None:
            unreadable.append(groups[i].label)
            continue
        for r, tf in h.items():
            if r in meta:
                hits[i][r] = hits[i].get(r, 0) + tf
    if unreadable and len(unreadable) == len(set(g.label for g in groups)):
        raise ValueError(f"{unreadable[0]!r} is in almost every passage; add a rarer word.")
    n = len(meta)
    avg = sum(dl_of(r) for r in meta) / max(n, 1)
    score: dict[int, float] = {}
    matched: dict[int, int] = {}
    for i, g in enumerate(groups):
        in_title = {r for r, t in titles.items() if g.text_rx.search(t)}
        in_bab = {r for r, t in babs.items() if g.text_rx.search(t)} if babs else set()
        rows = set(hits[i]) | in_title | in_bab
        idf = math.log(1 + (n - len(hits[i]) + 0.5) / (len(hits[i]) + 0.5))
        for r in rows:
            tf = hits[i].get(r, 0)
            s = idf * (tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * dl_of(r) / avg)) if tf else 0.0)
            if r in in_title:
                s += idf * 1.5
            if r in in_bab:
                s += idf * 1.5
            score[r] = score.get(r, 0.0) + s
            matched[r] = matched.get(r, 0) + 1
    order = sorted(score, key=lambda r: (-matched[r], -score[r], r))
    top, seen = [], set()
    for r in order:
        sec = section_of(r)
        if sec in seen:
            continue
        seen.add(sec)
        top.append(r)
        if len(top) == limit:
            break
    return top, [matched[r] for r in top], {}


def snippet(text: str, groups: list[Group], width: int = 170) -> str:
    t = re.sub(r"\s+", " ", text)
    pos = -1
    for g in groups:
        m = g.text_rx.search(t)
        if m and (pos < 0 or m.start() < pos):
            pos = m.start()
    i = max(0, pos - 60) if pos >= 0 else 0
    s = t[i:i + width]
    if i > 0:
        s = s.split(" ", 1)[-1]
    if i + width < len(t):
        s = s.rsplit(" ", 1)[0]
    return ("…" if i > 0 else "") + s + "…"
