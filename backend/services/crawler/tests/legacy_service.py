"""Exercise the original MySQL workflow against the PostgreSQL test fixtures."""
from services.crawler.service import CrawlerService
from services.crawler.utils import slugify_company


class LegacyCrawlerService(CrawlerService):
    def crawl_company(self, request, *, scheduled=False):
        company_id = request.company_id or slugify_company(request.company_name[0], request.website)
        return self._crawl_legacy(request, company_id, scheduled)

    def retry_failed_extractions(self, request):
        return self._retry_legacy(request)
