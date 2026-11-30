from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


DiscoveryState = Literal[
    "DISCOVERY_ONLY",
    "PENDING_TECHNICAL_VALIDATION",
    "PENDING_LICENSE_REVIEW",
]


@dataclass(frozen=True, slots=True)
class DiscoveryCandidate:
    """Publisher discovery reference; it is not a registered or pollable feed."""

    code: str
    category: str
    publisher: str
    discovery_reference: str | None
    state: DiscoveryState
    rights_state: str = "PENDING_LICENSE_REVIEW"
    direct_feed_url: None = None
    note: str = "Reference only. A direct RSS/Atom URL requires technical and rights review."


SOURCE_DISCOVERY_CATALOGUE: tuple[DiscoveryCandidate, ...] = (
    DiscoveryCandidate("wto_news", "import_export_trade", "World Trade Organization", "https://www.wto.org/english/res_e/webcas_e/rss_e.htm", "DISCOVERY_ONLY"),
    DiscoveryCandidate("mea_news", "import_export_trade", "Ministry of External Affairs (India)", "https://www.mea.gov.in/rss-feeds.htm", "DISCOVERY_ONLY"),
    DiscoveryCandidate("pib_news", "import_export_trade", "Press Information Bureau (India)", None, "PENDING_TECHNICAL_VALIDATION", note="Existing RSS candidate is local-development-only; its feed rights do not imply production or republication approval."),
    DiscoveryCandidate("rbi_news", "import_export_trade", "Reserve Bank of India", None, "PENDING_TECHNICAL_VALIDATION", note="Existing RSS candidate is local-development-only; its feed rights do not imply production or republication approval."),
    DiscoveryCandidate("dgft_news", "import_export_trade", "Directorate General of Foreign Trade (India)", None, "PENDING_TECHNICAL_VALIDATION"),
    DiscoveryCandidate("apeda_news", "import_export_trade", "APEDA (India)", None, "PENDING_TECHNICAL_VALIDATION"),
    DiscoveryCandidate("cbic_news", "import_export_trade", "Central Board of Indirect Taxes and Customs (India)", None, "PENDING_TECHNICAL_VALIDATION"),
    DiscoveryCandidate("nist_updates", "technology_cybersecurity", "National Institute of Standards and Technology", "https://www.nist.gov/coo/nist-rss-feeds", "DISCOVERY_ONLY"),
    DiscoveryCandidate("fda_medwatch", "healthcare_medicine_pharmaceuticals", "U.S. Food and Drug Administration (MedWatch)", "https://www.fda.gov/safety/medwatch-fda-safety-information-and-adverse-event-reporting-program/medwatch-rss-feed", "DISCOVERY_ONLY"),
    DiscoveryCandidate("ema_updates", "healthcare_medicine_pharmaceuticals", "European Medicines Agency", "https://www.ema.europa.eu/en/news-events/rss-feeds", "DISCOVERY_ONLY"),
    DiscoveryCandidate("who_updates", "healthcare_medicine_pharmaceuticals", "World Health Organization (Africa Regional Office reference)", "https://www.afro.who.int/rss-feeds", "DISCOVERY_ONLY"),
    DiscoveryCandidate("fao_updates", "agriculture_food", "Food and Agriculture Organization", "https://www.fao.org/newsroom/contacts/en", "DISCOVERY_ONLY", note="Publisher contact/discovery reference; no direct feed endpoint recorded."),
    DiscoveryCandidate("fews_net_updates", "agriculture_food", "FEWS NET", "https://fews.net/feeds", "DISCOVERY_ONLY"),
    DiscoveryCandidate("noaa_updates", "environment_climate", "National Oceanic and Atmospheric Administration", "https://www.noaa.gov/rss-feeds", "DISCOVERY_ONLY"),
    DiscoveryCandidate("cricket_news", "sports_cricket", "Cricket publisher candidates", None, "PENDING_TECHNICAL_VALIDATION", note="No publisher or direct feed selected; source discovery and rights review are pending."),
    DiscoveryCandidate("football_news", "sports_football", "Football publisher candidates", None, "PENDING_TECHNICAL_VALIDATION", note="No publisher or direct feed selected; source discovery and rights review are pending."),
    DiscoveryCandidate("formula_one_news", "sports_formula_one", "Formula 1 publisher candidates", None, "PENDING_TECHNICAL_VALIDATION", note="No publisher or direct feed selected; source discovery and rights review are pending."),
    DiscoveryCandidate("olympics_news", "sports_olympics", "Olympics publisher candidates", None, "PENDING_TECHNICAL_VALIDATION", note="No publisher or direct feed selected; source discovery and rights review are pending."),
    DiscoveryCandidate("other_sports_news", "sports_other", "Indian and international sports publisher candidates", None, "PENDING_TECHNICAL_VALIDATION", note="No publisher or direct feed selected; source discovery and rights review are pending."),
)


SOURCE_DISCOVERY_BY_CODE = {candidate.code: candidate for candidate in SOURCE_DISCOVERY_CATALOGUE}
