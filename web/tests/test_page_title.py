from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse
from django.utils.safestring import mark_safe
from django_dynamic_fixture import G

from accounts.backends import TWO_FACTOR_AUTH_SESSION_KEY
from accounts.models import User
from studies.models import Lab, Study, StudyType
from web.templatetags.web_extras import page_title

UNSAFE_NAME = "<script>alert('hi')</script> & co {0}"
ESCAPED_NAME = (
    "&lt;script&gt;alert(&#x27;hi&#x27;)&lt;/script&gt; &amp; co {0}"  # as in an <h1>
)


class PageTitleTagTestCase(SimpleTestCase):
    def test_escapes_plain_strings(self):
        html = page_title(UNSAFE_NAME)
        self.assertIn(f">{ESCAPED_NAME}</h1>", html)

        html = page_title(UNSAFE_NAME, right_side_elements=UNSAFE_NAME)
        self.assertIn(f">{ESCAPED_NAME}</h1>", html)
        self.assertIn(f"<div>{ESCAPED_NAME}</div>", html)

    def test_keeps_safe_html(self):
        html = page_title(
            mark_safe("<b>Title</b>"), right_side_elements=mark_safe("<a>Link</a>")
        )
        self.assertIn("<b>Title</b></h1>", html)
        self.assertIn("<div><a>Link</a></div>", html)


class PageTitlePagesTestCase(TestCase):
    """Pages whose title is a name that a user entered, or includes HTML."""

    def setUp(self):
        self.superuser = G(User, is_active=True, is_researcher=True, is_superuser=True)
        self.client.force_login(self.superuser)
        session = self.client.session
        session[TWO_FACTOR_AUTH_SESSION_KEY] = True
        session.save()
        self.lab = G(Lab, name=UNSAFE_NAME, slug="unsafe-lab", approved_to_test=True)

    def assertTitleEscaped(self, url):
        page = self.client.get(url)
        self.assertContains(page, f"{ESCAPED_NAME}</h1>")
        self.assertNotContains(page, UNSAFE_NAME)

    def test_study_detail_escapes_study_name(self):
        study = G(
            Study,
            name=UNSAFE_NAME,
            lab=self.lab,
            creator=self.superuser,
            study_type=StudyType.get_external(),
        )
        self.assertTitleEscaped(reverse("exp:study", kwargs={"pk": study.pk}))

    def test_public_lab_page_escapes_lab_name(self):
        self.assertTitleEscaped(reverse("web:lab-studies-list", args=[self.lab.slug]))

    def test_buttons_beside_title_are_not_escaped(self):
        page = self.client.get(reverse("exp:lab-list"))
        self.assertContains(page, "Create Lab</a>")

    def test_404_page_shows_image_in_title(self):
        request = RequestFactory().get("/missing/")
        request.user = self.superuser
        html = render_to_string("404.html", request=request)
        self.assertIn('<h1 class="mt-4 mb-4 text-center"><div class="pb-3"><img', html)
