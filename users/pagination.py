from rest_framework.pagination import PageNumberPagination


class StandardPagination(PageNumberPagination):
    """DRF page-number pagination that honours ``page_size``.

    The default paginator only exposes the server-side PAGE_SIZE, so list
    endpoints silently ignored the frontend's ``page_size`` requests.
    """

    page_size_query_param = 'page_size'
    max_page_size = 100


class CamelCasePagination(StandardPagination):
    """Same as StandardPagination but for clients that send ``pageSize``."""

    page_size_query_param = 'pageSize'
