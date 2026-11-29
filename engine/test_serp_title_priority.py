"""Exercise SERP title priority without changing candidate or price authority."""
import unittest
from unittest.mock import patch

import httpx

from .schemas import PositionIn
from .search import search_engine


HOST = 'supplier.example'
ROOT = f'https://{HOST}/product'
UNLABELLED = ROOT + '/unlabelled'
SHORTER = ROOT + '/different'
EXACT = ROOT + '/opaque'
NESTED = ROOT + '/nested'
CONFLICTING = ROOT + '/duplicated'
TAIL = ROOT + '/tail'
FOREIGN = 'https://foreign.example/product/also-exact'
ARTICLE = 'ABC123'


def provider_response() -> httpx.Response:
    """Return an ordered provider page with direct, nested and ambiguous titles."""
    return httpx.Response(200, text=f"""
    <yandexsearch><response><results><grouping><group>
      <doc><url>{UNLABELLED}</url><sitelinks>
        <sitelink><url>{NESTED}</url><title>{ARTICLE}</title></sitelink>
      </sitelinks></doc>
      <doc><url>{SHORTER}</url><title>{ARTICLE}-HDZ</title></doc>
      <doc><url>{CONFLICTING}</url><title>{ARTICLE}</title></doc>
      <doc><url>{CONFLICTING}</url><title>Другой товар</title></doc>
      <doc><url>{EXACT}</url><title>Изделие <hlword>{ARTICLE}</hlword></title></doc>
      <doc><url>{TAIL}</url><title>{'X' * 600} {ARTICLE}</title></doc>
      <doc><url>{FOREIGN}</url><title>{ARTICLE}</title></doc>
    </group></grouping></results></response></yandexsearch>
    """)


class SerpTitlePriorityTests(unittest.TestCase):
    def test_title_scope_and_unchanged_legacy_url_list(self):
        """Only the direct matching doc title can be prioritized, including on opaque URLs."""
        with (patch.object(search_engine.settings, 'xmlriver_user', 'fixture'),
              patch.object(search_engine.settings, 'xmlriver_key', 'fixture'),
              patch.object(search_engine, '_search_get', return_value=provider_response()) as transport):
            result = search_engine.search_on_sites('fixture', [HOST])
        transport.assert_called_once()
        self.assertEqual(list(result), [UNLABELLED, NESTED, SHORTER, CONFLICTING, EXACT, TAIL])
        hints = result.host_observations[HOST]['candidate_hints']
        self.assertEqual(set(hints), {SHORTER, EXACT})
        self.assertFalse(search_engine.serp_title_matches_article(hints[SHORTER], ARTICLE))
        self.assertTrue(search_engine.serp_title_matches_article(hints[EXACT], ARTICLE))

    def test_url_only_cache_leaves_provider_order_and_hints_unchanged(self):
        """A cached result without titles keeps the order without a search request."""
        from .search.session import research_session
        import time

        cached = [UNLABELLED, EXACT]
        with (patch.object(search_engine.settings, 'xmlriver_user', 'fixture'),
              patch.object(search_engine.settings, 'xmlriver_key', 'fixture'),
              patch.object(search_engine.DiscoveryCache, 'get', return_value=cached),
              patch.object(search_engine, '_search_get') as transport,
              research_session(deadline=time.monotonic()+30)):
            result = search_engine.search_on_sites('fixture', [HOST])
        transport.assert_not_called()
        self.assertEqual(list(result), cached)
        self.assertNotIn('candidate_hints', result.host_observations[HOST])

    def test_native_queue_prefers_the_hint_but_requires_card_proof(self):
        """Drive the actual response storage and scheduler; give the exact card no price."""
        from .test_catalogue_unknown import CatalogueUnknownTests

        fixture = CatalogueUnknownTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.hosts = [HOST]
        captured = []

        def no_quote(store, identity, position, url, **kwargs):
            """Record attempted card order without delivering any price evidence."""
            captured.append(url)
            return None

        search_on_sites = search_engine.search_on_sites
        name = 'Изделие'
        article_position = PositionIn(number=1, name=name, type_mark=ARTICLE, unit='шт', qty=1,
                                      source_evidence={'reader':'native_pdf',
                                        'cells':{'name':name,'article':ARTICLE,'model':'','maker':'DKC'}})
        with (patch.object(search_engine.settings, 'xmlriver_user', 'fixture'),
              patch.object(search_engine.settings, 'xmlriver_key', 'fixture'),
              patch.object(search_engine, '_search_get', return_value=provider_response()),
              patch.object(search_engine.DiscoveryCache, 'get', return_value=None),
              patch.object(search_engine.DiscoveryCache, 'put')):
            _, public = fixture.job([article_position], search=search_on_sites, capture=no_quote)
        self.assertEqual(public['status'], 'done', public.get('error'))
        self.assertEqual(captured, [EXACT, UNLABELLED, NESTED, SHORTER, CONFLICTING, TAIL])
        self.assertEqual(public['rows'][0]['found'], 0)
        self.assertFalse(public['rows'][0]['offers'])


if __name__ == '__main__':
    unittest.main()
