"""The paginated list of transactions."""
from datetime import date, datetime, timezone

from apps.budgets.test_api import GraphQLTestCase
from apps.stores.models import Store

STORES = '''
query($page: Int) { stores(pageCount: 2, pageNumber: $page) {
  numPages pageData { description }
} }'''


class TransactionListTests(GraphQLTestCase):
	def test_transactions_of_one_day_keep_their_order_across_pages(self):
		for hour in (3, 1, 5, 2, 4):
			Store.objects.create(user=self.user, amount=1, description=f'at {hour}',
				action_date=date(2026, 1, 1), created_at=datetime(2026, 1, 1, hour, tzinfo=timezone.utc))

		pages = [self.ok(STORES, page=page)['stores'] for page in (1, 2, 3)]
		self.assertEqual(pages[0]['numPages'], 3)
		listed = [row['description'] for page in pages for row in page['pageData']]
		self.assertEqual(listed, ['at 5', 'at 4', 'at 3', 'at 2', 'at 1'])
