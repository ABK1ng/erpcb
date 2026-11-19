from django.views.generic import TemplateView


class StubView(TemplateView):
    """Заглушка для разделов, которые ещё не сделаны."""
    template_name = 'warehouse/stub.html'
    page_title = 'Раздел'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['page_title'] = self.page_title
        return ctx