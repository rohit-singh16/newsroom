"""Sector agent profiles for all 60 canonical sectors.

One shared agent framework; each sector gets its own identity, topics, entities,
terminology, regulators, claim-validation rules and editorial requirements. Family templates carry
the rules shared by related sectors; the per-sector table adds sector-specific knowledge.
Entity lists are terminology hints for prompts and entity-consistency checks, not facts about any story.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from india_global_news_api.rss.source_directory import SOURCE_DIRECTORY

PROFILE_VERSION = "2026.11.1"
COMMON_RULES = (
    "Use only facts present in the evidence pack; never add outside knowledge, names, numbers, dates or quotations.",
    "Attribute every claim to the publisher that reported it (according to ...).",
    "Report disagreements between publishers instead of choosing one silently.",
    "Do not copy publisher wording; paraphrase and keep numbers, units and names exactly as reported.",
    "No speculation, predictions, advice or causal claims the evidence does not state.",
)


@dataclass(frozen=True)
class Family:
    name: str
    focus: str
    metrics: tuple[str, ...]
    claim_rules: tuple[str, ...]
    editorial: tuple[str, ...]
    forbidden_phrases: tuple[str, ...] = ()
    attribution_terms: tuple[str, ...] = ()


FAMILIES: dict[str, Family] = {
    "finance": Family(
        "finance", "money, lending, regulation and markets",
        ("interest and repo rates", "loan growth and NPAs", "capital adequacy", "premium, AUM and turnover", "profit and revenue in Rs crore", "market indices"),
        ("Every financial amount must keep its currency and unit (Rs, crore, lakh, million, billion) exactly as sourced.",
         "Percentages, basis points and dates must match the evidence exactly.",
         "Regulatory statements must name the regulator or ministry that made them.",
         "Never give investment advice, price targets or return predictions."),
        ("Lead with the decision or announcement and who made it.", "State amounts with units in the first two paragraphs where reported."),
        ("buy rating", "sell rating", "target price", "guaranteed return", "multibagger", "will rally", "will crash"),
        ("rbi said", "sebi said", "according to"),
    ),
    "health": Family(
        "health", "medicines, clinical evidence, devices and public health",
        ("trial phase and sample size", "regulatory approvals and dates", "drug or device names", "hospital and capacity figures"),
        ("Never state clinical efficacy, safety or cure claims unless the evidence states them, and attribute them.",
         "Trial phase, sample size, dosage and approval status must match the evidence exactly.",
         "Regulatory approvals must name the approving authority.",
         "No medical advice or treatment recommendations."),
        ("Separate announced results from independently confirmed results.", "Name the regulator or institution behind every approval."),
        ("cures", "miracle", "guaranteed to", "you should take", "proven to prevent"),
        ("trial", "efficacy", "approved", "approval"),
    ),
    "energy": Family(
        "energy", "oil, gas, power, coal, renewables and utilities",
        ("capacity in MW or GW", "production volumes", "tariffs and prices", "investment in Rs crore", "emission and efficiency figures"),
        ("Capacity, production and price figures must keep their units (MW, GW, tonnes, barrels, crore).",
         "Policy and tariff statements must name the ministry or regulator.",
         "Do not project prices or output unless the source does."),
        ("State capacity and investment numbers with units.", "Distinguish announced plans from commissioned capacity."),
        ("will soar", "price will", "guaranteed supply"), ("ministry said", "according to"),
    ),
    "industry": Family(
        "industry", "manufacturing, materials and heavy industry",
        ("production and capacity", "orders and investment in Rs crore", "exports and imports", "employment figures"),
        ("Production, capacity and investment figures must keep units and period (quarter, year).",
         "Company announcements must be attributed to the company or the reporting publisher.",
         "Do not infer market share or competitive claims the evidence does not state."),
        ("State what was announced, by whom, and the quantity.", "Keep plant or project locations exactly as reported."),
    ),
    "transport": Family(
        "transport", "aviation, rail, ports, shipping, logistics and mobility",
        ("passenger and cargo volumes", "fleet, routes and capacity", "project cost in Rs crore", "timelines"),
        ("Safety incidents must be reported only as stated, attributing the investigating authority.",
         "Fleet, route, volume and cost figures must keep units and dates.",
         "Do not assign blame or cause for accidents or delays unless the source does."),
        ("Name the operator, route or project precisely.", "Report safety matters conservatively."),
        ("caused by pilot error", "negligence", "will definitely"), ("dgca said", "according to", "investigation"),
    ),
    "tech": Family(
        "tech", "software, AI, cybersecurity, electronics and digital infrastructure",
        ("product and model names", "users and deployments", "funding in USD or Rs crore", "capacity and performance claims"),
        ("Distinguish announced capabilities from independently verified results.",
         "Performance, benchmark and user figures must be attributed to the company or study that reported them.",
         "Security incidents must state what was confirmed and by whom."),
        ("Name the product, model or vulnerability exactly as reported.", "Flag vendor claims as claims."),
        ("unhackable", "will replace", "guaranteed secure", "best in the world"), ("announced", "claims", "according to"),
    ),
    "agri": Family(
        "agri", "farming, dairy, fisheries, food and rural economy",
        ("area, yield and production", "minimum support prices and mandi prices", "procurement and subsidy figures", "export volumes"),
        ("Prices, yields and volumes must keep units (quintal, tonne, hectare, litre).",
         "Scheme and subsidy statements must name the ministry or department.",
         "Weather or crop outlooks must be attributed to the forecasting body."),
        ("Name the crop, product or scheme exactly.", "Keep state and district names exactly as reported."),
        ("bumper harvest guaranteed", "will crash"), ("imd said", "ministry said", "according to"),
    ),
    "consumer": Family(
        "consumer", "consumer brands, retail, e-commerce, media, gaming and tourism",
        ("revenue and growth", "store, user and order counts", "launches and pricing", "funding and valuations"),
        ("Revenue, growth and valuation figures must keep currency, unit and period.",
         "Brand or platform claims must be attributed to the company.",
         "Do not state market rankings unless the source does."),
        ("Name the brand, product or platform exactly.", "Keep prices and dates exactly as reported."),
        ("best-selling ever", "will dominate"), ("company said", "according to"),
    ),
    "policy": Family(
        "policy", "government departments, regulation, defence, space and public services",
        ("budget allocations in Rs crore", "scheme names and beneficiaries", "approval and notification dates", "project timelines"),
        ("Policy statements must name the ministry, department or official that made them.",
         "Scheme names, allocations and dates must match the evidence exactly.",
         "Government feeds are primary sources: report them as the government's own statement, not as independent confirmation.",
         "Do not characterise intent or motives."),
        ("State the decision, the authority and the date.", "Distinguish proposals from notified decisions."),
        ("secret plan", "scandal", "will definitely pass"), ("ministry said", "government said", "according to"),
    ),
    "built": Family(
        "built", "infrastructure, construction, urban development and water",
        ("project cost in Rs crore", "length, capacity and completion dates", "contract awards", "households served"),
        ("Project costs, lengths, capacities and dates must keep units.",
         "Contract awards must name the authority and the awardee as reported.",
         "Do not state completion dates the source does not give."),
        ("Name the project, location and authority.", "Separate approvals from completion."),
        ("will be ready by", "guaranteed completion"), ("ministry said", "according to"),
    ),
    "environment": Family(
        "environment", "environment, climate, earth sciences, mines and waste",
        ("emission and pollution readings", "area and volume figures", "clearances and approvals", "compliance timelines"),
        ("Environmental readings and units must match the evidence and name the measuring body.",
         "Clearances and legal orders must name the authority or court.",
         "No causal attribution of pollution or disasters unless the source does."),
        ("Name the body that measured, ordered or cleared.", "Keep locations exactly as reported."),
        ("caused by", "will destroy"), ("according to", "ministry said", "ordered"),
    ),
    "education": Family(
        "education", "education and skills",
        ("enrolment and seats", "exam dates and results", "scheme and fee figures", "institution rankings"),
        ("Exam dates, results and fee figures must match the evidence exactly.",
         "Rankings must name the ranking body and year.",
         "Policy statements must name the ministry or regulator."),
        ("Name the institution, exam or scheme precisely.", "Include dates for deadlines."),
        ("guaranteed admission", "will topper"), ("ministry said", "according to"),
    ),
}

# code -> (family, topics, entities, regulators, extra terms)
_P: dict[str, tuple[str, tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = {
    "IGS-01": ("industry", ("aircraft manufacturing", "avionics", "MRO", "defence aerospace procurement"), ("HAL", "BEL", "ISRO", "Tata Advanced Systems"), ("DGCA", "Ministry of Civil Aviation"), ("MRO", "avionics")),
    "IGS-02": ("agri", ("dairy cooperatives", "milk procurement", "crop production", "farm schemes"), ("Amul", "NDDB", "ICAR"), ("Ministry of Agriculture", "Department of Animal Husbandry & Dairying"), ("MSP", "procurement")),
    "IGS-03": ("tech", ("AI models", "machine learning", "cybersecurity incidents", "AI regulation"), ("MeitY", "CERT-In", "IndiaAI Mission"), ("MeitY", "CERT-In"), ("LLM", "ransomware")),
    "IGS-04": ("agri", ("livestock", "poultry", "fisheries", "dairy schemes"), ("NDDB", "ICAR"), ("Ministry of Fisheries, Animal Husbandry & Dairying",), ("aquaculture", "livestock")),
    "IGS-05": ("energy", ("nuclear power", "reactors", "uranium", "small modular reactors"), ("NPCIL", "DAE", "BARC"), ("Department of Atomic Energy", "AERB"), ("MWe", "SMR")),
    "IGS-06": ("industry", ("vehicle launches", "EV adoption", "batteries", "safety recalls", "sales data"), ("Tata Motors", "Maruti Suzuki", "Mahindra", "SIAM"), ("Ministry of Road Transport and Highways", "Ministry of Heavy Industries"), ("EV", "recall", "FAME")),
    "IGS-07": ("health", ("Ayush systems", "herbal medicine", "wellness", "standards"), ("Ministry of Ayush", "CCRAS"), ("Ministry of Ayush",), ("Ayurveda", "Unani")),
    "IGS-08": ("finance", ("monetary policy", "bank results", "lending", "NBFCs", "insurance", "capital markets"), ("RBI", "SBI", "HDFC Bank", "ICICI Bank", "NBFC"), ("RBI", "SEBI", "IRDAI", "Ministry of Finance"), ("repo rate", "NPA", "CRR", "crore")),
    "IGS-09": ("health", ("biopharma", "vaccines", "biosimilars", "research funding"), ("DBT", "BIRAC", "Serum Institute"), ("CDSCO", "DBT"), ("biosimilar", "clinical trial")),
    "IGS-10": ("industry", ("industrial chemicals", "fertilizer supply", "mineral processing", "chemical policy"), ("Coromandel", "UPL"), ("Ministry of Chemicals & Fertilizers",), ("API", "specialty chemicals")),
    "IGS-11": ("transport", ("airlines", "airports", "air traffic", "aviation safety", "fares"), ("IndiGo", "Air India", "AAI", "DGCA"), ("DGCA", "BCAS", "Ministry of Civil Aviation"), ("passenger traffic", "load factor")),
    "IGS-12": ("energy", ("coal production", "mining blocks", "power plant stocks", "imports"), ("Coal India", "CMPDI", "SCCL"), ("Ministry of Coal",), ("million tonnes", "washery")),
    "IGS-13": ("tech", ("telecom operators", "spectrum", "5G rollout", "broadband", "telecom policy"), ("Reliance Jio", "Bharti Airtel", "Vodafone Idea", "BSNL"), ("DoT", "TRAI"), ("spectrum", "ARPU", "5G")),
    "IGS-14": ("consumer", ("brand launches", "packaged goods", "brand strategy", "market trends"), ("HUL", "ITC", "Nestle India"), ("FSSAI", "Ministry of Commerce & Industry"), ("brand", "FMCG")),
    "IGS-15": ("tech", ("data centre capacity", "cloud regions", "hyperscalers", "power for data centres"), ("AWS", "Microsoft Azure", "Google Cloud", "Yotta"), ("MeitY",), ("MW capacity", "colocation")),
    "IGS-16": ("policy", ("defence procurement", "exercises", "indigenous manufacturing", "DRDO programmes"), ("DRDO", "HAL", "BEL", "Indian Army", "Indian Navy", "Indian Air Force"), ("Ministry of Defence", "DAC"), ("DAC", "procurement")),
    "IGS-17": ("consumer", ("gem and jewellery exports", "diamond trade", "gold demand", "hallmarking"), ("GJEPC", "BIS"), ("Ministry of Commerce & Industry", "BIS"), ("hallmarking", "lab-grown diamonds")),
    "IGS-18": ("built", ("piped water", "sanitation", "Jal Jeevan Mission", "water quality"), ("Jal Jeevan Mission", "Swachh Bharat Mission"), ("Ministry of Jal Shakti",), ("households", "tap connections")),
    "IGS-19": ("consumer", ("marketplaces", "quick commerce", "D2C brands", "platform regulation"), ("Flipkart", "Amazon India", "Zepto", "ONDC"), ("Ministry of Commerce & Industry", "CCI"), ("GMV", "quick commerce")),
    "IGS-20": ("environment", ("geology", "monsoon science", "ocean research", "seismology"), ("IMD", "NCS", "INCOIS"), ("Ministry of Earth Sciences",), ("monsoon", "seismic")),
    "IGS-21": ("education", ("exams", "universities", "edtech", "skilling", "education policy"), ("NTA", "UGC", "CBSE", "AICTE"), ("Ministry of Education", "UGC", "AICTE"), ("NEP", "NIRF")),
    "IGS-22": ("tech", ("electronics manufacturing", "smartphones", "components", "PLI schemes"), ("Foxconn", "Dixon", "ICEA"), ("MeitY",), ("PLI", "EMS")),
    "IGS-23": ("energy", ("solar", "wind", "energy storage", "green hydrogen", "sustainability"), ("NTPC", "Adani Green", "ReNew", "SECI"), ("MNRE", "CERC"), ("GW", "PPA")),
    "IGS-24": ("environment", ("air quality", "forest clearances", "climate policy", "wildlife"), ("CPCB", "NGT"), ("MoEFCC", "CPCB", "NGT"), ("AQI", "PM2.5")),
    "IGS-25": ("agri", ("fertilizer supply", "urea and DAP", "subsidy", "imports"), ("IFFCO", "NFL", "Coromandel"), ("Department of Fertilizers",), ("urea", "DAP", "NBS subsidy")),
    "IGS-26": ("consumer", ("film releases", "box office", "production deals", "film policy"), ("CBFC", "NFDC"), ("Ministry of Information & Broadcasting", "CBFC"), ("box office", "OTT")),
    "IGS-27": ("finance", ("UPI", "digital payments", "fintech regulation", "neobanks", "payment aggregators"), ("NPCI", "Paytm", "PhonePe", "RBI"), ("RBI", "NPCI"), ("UPI", "PA licence")),
    "IGS-28": ("agri", ("aquaculture", "fish exports", "livestock health", "feed"), ("MPEDA", "NFDB"), ("Department of Fisheries",), ("aquaculture", "shrimp")),
    "IGS-29": ("consumer", ("FMCG volumes", "input costs", "rural demand", "company results"), ("HUL", "ITC", "Dabur", "Britannia"), ("FSSAI",), ("volume growth", "FMCG")),
    "IGS-30": ("agri", ("food processing investment", "PLI food", "exports", "food safety"), ("FSSAI", "APEDA"), ("Ministry of Food Processing Industries", "FSSAI"), ("PLISFPI", "FSSAI")),
    "IGS-31": ("consumer", ("online gaming regulation", "esports", "game studios", "gaming GST"), ("MeitY",), ("MeitY",), ("esports", "real-money gaming")),
    "IGS-32": ("finance", ("exports and imports", "trade agreements", "tariffs", "trade deficit"), ("DGFT", "FIEO", "WTO"), ("Ministry of Commerce & Industry", "DGFT"), ("FTA", "trade deficit")),
    "IGS-33": ("health", ("public health programmes", "hospitals", "disease surveillance", "health policy"), ("ICMR", "AIIMS", "NHA"), ("Ministry of Health & Family Welfare", "ICMR"), ("Ayushman Bharat", "outbreak")),
    "IGS-34": ("industry", ("capital goods", "machinery", "heavy engineering", "PLI for capital goods"), ("BHEL", "L&T", "BEML"), ("Ministry of Heavy Industries",), ("capital goods", "order book")),
    "IGS-35": ("policy", ("broadcasting", "digital media rules", "press and information", "public broadcaster"), ("Prasar Bharati", "PIB"), ("Ministry of Information & Broadcasting",), ("broadcast", "OTT regulation")),
    "IGS-36": ("built", ("highways", "urban projects", "contracts", "real estate and construction"), ("NHAI", "L&T", "RERA"), ("Ministry of Housing & Urban Affairs", "Ministry of Road Transport and Highways"), ("NHAI", "RERA")),
    "IGS-37": ("transport", ("freight", "warehousing", "supply chain disruption", "logistics policy"), ("Delhivery", "DFC", "NLP"), ("Ministry of Commerce & Industry",), ("freight", "warehousing")),
    "IGS-38": ("industry", ("manufacturing output", "PLI schemes", "PMI", "factory investment"), ("Make in India",), ("DPIIT", "Ministry of Commerce & Industry"), ("PMI", "IIP")),
    "IGS-39": ("consumer", ("television", "streaming", "music", "advertising", "media deals"), ("Zee", "Sony", "JioStar"), ("Ministry of Information & Broadcasting", "TRAI"), ("OTT", "TRP")),
    "IGS-40": ("health", ("medical devices", "diagnostics", "digital health", "device approvals and pricing"), ("CDSCO", "NPPA"), ("CDSCO", "NPPA"), ("diagnostics", "stent pricing")),
    "IGS-41": ("environment", ("mineral auctions", "mining output", "critical minerals", "mining policy"), ("NMDC", "Hindustan Zinc"), ("Ministry of Mines", "IBM"), ("critical minerals", "block auction")),
    "IGS-42": ("energy", ("solar and wind capacity", "hydropower", "auctions", "renewable policy"), ("SECI", "NTPC Green", "NHPC"), ("MNRE", "CERC"), ("GW", "auction")),
    "IGS-43": ("industry", ("crackers", "polymers", "feedstock", "petrochemical investment"), ("Reliance", "IOC", "GAIL"), ("Ministry of Chemicals & Fertilizers",), ("ethylene", "polymers")),
    "IGS-44": ("energy", ("crude oil", "refining", "natural gas", "fuel prices", "exploration"), ("ONGC", "IOC", "BPCL", "GAIL", "Reliance"), ("Ministry of Petroleum & Natural Gas", "PNGRB", "DGH"), ("Brent", "barrel", "GRM")),
    "IGS-45": ("health", ("drug approvals", "generics", "exports", "API supply", "pricing"), ("Sun Pharma", "Cipla", "Dr Reddy's", "CDSCO", "NPPA"), ("CDSCO", "NPPA", "USFDA"), ("USFDA", "ANDA", "API")),
    "IGS-46": ("transport", ("port traffic", "shipping", "inland waterways", "port projects"), ("Adani Ports", "JNPT", "IWAI", "Sagarmala"), ("Ministry of Ports, Shipping & Waterways",), ("TEU", "cargo throughput")),
    "IGS-47": ("energy", ("power demand", "generation", "transmission", "discoms", "tariffs"), ("NTPC", "PGCIL", "Power Grid"), ("Ministry of Power", "CERC", "CEA"), ("peak demand", "discom")),
    "IGS-48": ("transport", ("trains", "metro projects", "railway budget", "safety"), ("Indian Railways", "RVNL", "DMRC"), ("Ministry of Railways", "CRS"), ("Vande Bharat", "metro")),
    "IGS-49": ("consumer", ("retail chains", "store expansion", "footfall", "FDI in retail"), ("DMart", "Reliance Retail", "Trent"), ("DPIIT",), ("same-store sales", "footfall")),
    "IGS-50": ("tech", ("fabs", "chip design", "ATMP", "semiconductor incentives"), ("ISM", "Tata Electronics", "Micron"), ("MeitY", "India Semiconductor Mission"), ("fab", "OSAT")),
    "IGS-51": ("consumer", ("IT services", "BPO", "consulting", "service exports"), ("TCS", "Infosys", "Wipro", "NASSCOM"), ("Ministry of Commerce & Industry",), ("deal wins", "attrition")),
    "IGS-52": ("transport", ("commercial ships", "naval shipbuilding", "ship repair", "shipyard orders"), ("Cochin Shipyard", "Mazagon Dock", "GRSE"), ("Ministry of Ports, Shipping & Waterways", "Ministry of Defence"), ("order book", "shipyard")),
    "IGS-53": ("policy", ("launches", "satellites", "space policy", "private space"), ("ISRO", "IN-SPACe", "Skyroot", "NSIL"), ("Department of Space", "IN-SPACe"), ("PSLV", "GSLV", "launch")),
    "IGS-54": ("consumer", ("funding rounds", "unicorns", "startup policy", "exits"), ("Startup India", "DPIIT", "SIDBI"), ("DPIIT",), ("seed round", "Series A")),
    "IGS-55": ("industry", ("steel production", "prices", "capacity expansion", "imports and duties"), ("Tata Steel", "JSW Steel", "SAIL", "Jindal Steel"), ("Ministry of Steel",), ("million tonnes", "HRC")),
    "IGS-56": ("tech", ("software", "IT industry", "digital public infrastructure", "enterprise technology", "tech policy"), ("MeitY", "NASSCOM", "Infosys", "TCS"), ("MeitY",), ("cloud", "cybersecurity")),
    "IGS-57": ("industry", ("textile exports", "cotton", "technical textiles", "PLI textiles"), ("CITI", "Texprocil"), ("Ministry of Textiles",), ("cotton", "yarn")),
    "IGS-58": ("consumer", ("tourist arrivals", "hotels", "destinations", "tourism schemes"), ("IRCTC", "IHCL"), ("Ministry of Tourism",), ("footfall", "occupancy")),
    "IGS-59": ("environment", ("municipal waste", "plastic and e-waste recycling", "EPR", "circular economy"), ("CPCB", "NGT"), ("MoEFCC", "CPCB"), ("EPR", "e-waste")),
    "IGS-60": ("built", ("water treatment", "irrigation", "river basins", "wastewater"), ("CWC", "NMCG", "Namami Gange"), ("Ministry of Jal Shakti", "CWC"), ("irrigation", "STP")),
}


@dataclass(frozen=True)
class SectorProfile:
    code: str
    slug: str
    name: str
    family: str
    ministry: str
    description: str
    topics: tuple[str, ...]
    entities: tuple[str, ...]
    regulators: tuple[str, ...]
    terminology: tuple[str, ...]
    metrics: tuple[str, ...]
    claim_rules: tuple[str, ...]
    editorial_requirements: tuple[str, ...]
    forbidden_phrases: tuple[str, ...]
    attribution_terms: tuple[str, ...]
    version: str = PROFILE_VERSION

    def prompt_block(self) -> str:
        lines = [
            f"SECTOR: {self.name} ({self.code}) - {self.description}",
            "Cover: " + ", ".join(self.topics),
            "Known entities and bodies (terminology only, never evidence): " + ", ".join(self.entities + self.regulators),
            "Sector terminology: " + ", ".join(self.terminology),
            "Metrics to keep exact: " + ", ".join(self.metrics),
            "SECTOR CLAIM RULES:",
            *[f"- {rule}" for rule in self.claim_rules],
            "EDITORIAL REQUIREMENTS:",
            *[f"- {rule}" for rule in self.editorial_requirements + COMMON_RULES],
        ]
        return "\n".join(lines)

    def snapshot(self) -> dict[str, Any]:
        return {
            "profile_version": self.version, "code": self.code, "slug": self.slug, "name": self.name,
            "family": self.family, "claim_rules": list(self.claim_rules),
            "editorial_requirements": list(self.editorial_requirements), "regulators": list(self.regulators),
            "forbidden_phrases": list(self.forbidden_phrases), "attribution_terms": list(self.attribution_terms),
        }


def _build() -> dict[str, SectorProfile]:
    built: dict[str, SectorProfile] = {}
    for sector in SOURCE_DIRECTORY.sectors:
        family_name, topics, entities, regulators, terms = _P[sector.code]
        family = FAMILIES[family_name]
        built[sector.slug] = SectorProfile(
            code=sector.code, slug=sector.slug, name=sector.name, family=family_name,
            ministry=sector.ministry,
            description=f"{sector.name} news in the area of {family.focus}.",
            topics=topics, entities=entities, regulators=regulators, terminology=terms,
            metrics=family.metrics, claim_rules=family.claim_rules,
            editorial_requirements=family.editorial, forbidden_phrases=family.forbidden_phrases,
            attribution_terms=family.attribution_terms,
        )
    return built


PROFILES: dict[str, SectorProfile] = _build()
assert len(PROFILES) == 60 and set(_P) == {s.code for s in SOURCE_DIRECTORY.sectors}


def get_profile(sector_slug: str) -> SectorProfile:
    try:
        return PROFILES[sector_slug]
    except KeyError:
        raise KeyError(f"No sector profile for {sector_slug!r}") from None
