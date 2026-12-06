import hashlib
import json

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import models
from django.dispatch import receiver
from modelcluster.fields import ParentalKey, ParentalManyToManyField
from modelcluster.models import ClusterableModel
from wagtail import blocks
from wagtail.admin.panels import FieldPanel, HelpPanel, InlinePanel
from wagtail.contrib.routable_page.models import RoutablePageMixin, path
from wagtail.fields import StreamField
from wagtail.images.blocks import ImageChooserBlock
from wagtail.models import Orderable, Page, Site
from wagtail.signals import page_published
from wagtail.snippets.models import register_snippet
from wagtailmarkdown.blocks import MarkdownBlock

from .post_processing import body_has_math, format_minutes, render_blog_body
from .site_urls import page_path_for_site

BLOG_BODY_RENDER_VERSION = "console-v2"
APPLET_CATALOG = (
    {
        "title": "Loser’s bracket, winner’s bias",
        "path": "applets/loser-winner.html",
    },
    {
        "title": "PageRank, forward and reverse",
        "path": "applets/pagerank-forward-reverse.html",
    },
    {
        "title": "Volume cancellation",
        "path": "applets/pagerank-volume-cancel.html",
    },
    {
        "title": "Hot 100 by alpha",
        "path": "applets/hot-100-by-alpha.html",
    },
)


class CodeBlock(blocks.StructBlock):
    language = blocks.CharBlock(
        required=False,
        help_text="Language hint for syntax highlighting (e.g. python, js).",
    )
    code = blocks.TextBlock()

    class Meta:
        icon = "code"
        label = "Code"


class ImageBlock(blocks.StructBlock):
    image = ImageChooserBlock(required=True)
    caption = blocks.CharBlock(
        required=False,
        help_text="Optional caption shown under the image.",
    )

    def bulk_to_python(self, values):
        normalized = []
        for value in values:
            if value is None or isinstance(value, dict):
                normalized.append(value)
            else:
                normalized.append({"image": value, "caption": ""})
        return super().bulk_to_python(normalized)

    def to_python(self, value):
        if value is None:
            return super().to_python({"image": None, "caption": ""})
        if isinstance(value, dict):
            return super().to_python(value)
        # Backwards-compatibility: previous ImageChooserBlock value.
        return super().to_python({"image": value, "caption": ""})

    class Meta:
        icon = "image"
        label = "Image"


class GlossaryTermBlock(blocks.StructBlock):
    term = blocks.CharBlock(required=True)
    definition = blocks.TextBlock(required=True)
    aliases = blocks.CharBlock(
        required=False,
        help_text="Optional aliases (comma-separated).",
    )

    class Meta:
        icon = "help"
        label = "Glossary Term"


class GlossaryBlock(blocks.StructBlock):
    terms = blocks.ListBlock(GlossaryTermBlock(), help_text="Glossary terms for this post.")
    auto_link = blocks.BooleanBlock(
        required=False,
        default=False,
        help_text="Auto-link matching terms in the post body.",
    )
    show_list = blocks.BooleanBlock(
        required=False,
        default=False,
        help_text="Show a glossary list at this position.",
    )

    class Meta:
        icon = "list-ul"
        label = "Glossary"


class KeyTakeawayBlock(blocks.StructBlock):
    title = blocks.CharBlock(required=False, help_text="Optional label (e.g. Key takeaway).")
    color = blocks.ChoiceBlock(
        required=False,
        default="blue",
        choices=[
            ("blue", "Blue"),
            ("purple", "Purple"),
            ("pink", "Pink"),
            ("gold", "Gold"),
        ],
        help_text="Accent color for the callout.",
    )
    body = MarkdownBlock(required=True)

    class Meta:
        icon = "success"
        label = "Key Takeaway"


class AppletEmbedBlock(blocks.StructBlock):
    title = blocks.CharBlock(
        required=True,
        help_text="Accessible title for the iframe content.",
    )
    src = blocks.CharBlock(
        required=True,
        help_text="Path to an applet under /static/applets/ (for example /static/applets/loser-winner.html).",
    )
    lazy_load = blocks.BooleanBlock(
        required=False,
        default=True,
        help_text="Lazy-load the iframe (recommended). Disable only when immediate load is required.",
    )
    use_full_height = blocks.BooleanBlock(
        required=False,
        default=False,
        help_text="Ignore max height and auto-resize iframe to full applet content height.",
    )
    max_height = blocks.IntegerBlock(
        required=False,
        min_value=120,
        help_text=(
            "Optional maximum iframe height (px). "
            "If applet content exceeds this, it scrolls inside the frame."
        ),
    )
    style_overrides = blocks.TextBlock(
        required=False,
        help_text="Optional inline style overrides for the iframe element (CSS declarations).",
    )

    def clean(self, value):
        cleaned = super().clean(value)
        src = (cleaned.get("src") or "").strip()
        if not src.startswith("/static/applets/"):
            raise ValidationError({"src": "Applet source must start with /static/applets/."})
        if src.startswith("//"):
            raise ValidationError({"src": "Protocol-relative URLs are not allowed."})
        return cleaned

    class Meta:
        icon = "media"
        label = "Applet Embed"


# Base blocks that can be used both at top-level and inside collapsible sections
BASE_BLOCKS = [
    ("markdown", MarkdownBlock()),
    ("paragraph", blocks.RichTextBlock()),
    ("heading", blocks.CharBlock(form_classname="title")),
    ("image", ImageBlock()),
    ("code", CodeBlock()),
    ("raw_html", blocks.RawHTMLBlock()),
    ("quote", blocks.TextBlock()),
    ("glossary", GlossaryBlock()),
    ("takeaway", KeyTakeawayBlock()),
    ("applet_embed", AppletEmbedBlock()),
]


class CollapsibleBlock(blocks.StructBlock):
    """A collapsible/spoiler block that can contain any other block types."""

    category = blocks.ChoiceBlock(
        required=False,
        default="",
        choices=[
            ("", "Default"),
            ("explainer", "Explainer"),
            ("technical", "Technical"),
            ("extra", "Extra"),
            ("subquest", "Side Quest"),
        ],
        help_text="Optional category to color-code the collapsible.",
    )
    title = blocks.CharBlock(
        required=True,
        help_text="The summary text shown when collapsed (e.g., 'Click to reveal')",
    )
    open_by_default = blocks.BooleanBlock(
        required=False,
        default=False,
        help_text="If checked, the content will be visible by default",
    )
    content = blocks.StreamBlock(
        BASE_BLOCKS,
        help_text="The content to show when expanded",
    )

    class Meta:
        icon = "collapse-down"
        label = "Collapsible Section"
        template = "blog/blocks/collapsible_block.html"


@register_snippet
class BlogAuthor(models.Model):
    """An author imported from Ghost or maintained in Wagtail."""

    ghost_id = models.CharField(max_length=64, unique=True, null=True, blank=True)
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True)
    bio = models.TextField(blank=True)
    website = models.URLField(blank=True)

    panels = [
        FieldPanel("name"),
        FieldPanel("slug"),
        FieldPanel("bio"),
        FieldPanel("website"),
    ]

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


@register_snippet
class BlogTag(models.Model):
    """A tag imported from Ghost or maintained in Wagtail."""

    ghost_id = models.CharField(max_length=64, unique=True, null=True, blank=True)
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True)
    description = models.TextField(blank=True)

    panels = [
        FieldPanel("name"),
        FieldPanel("slug"),
        FieldPanel("description"),
    ]

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


@register_snippet
class BlogSeries(ClusterableModel):
    """An editorial sequence whose posts have an explicit reading order."""

    class Status(models.TextChoices):
        ONGOING = "ongoing", "Ongoing"
        COMPLETE = "complete", "Complete"

    title = models.CharField(max_length=255)
    slug = models.SlugField(
        max_length=255,
        unique=True,
        help_text="Stable public URL segment used under /series/.",
    )
    description = models.TextField(blank=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.ONGOING,
    )
    next_up = models.CharField(
        max_length=255,
        blank=True,
        help_text="Optional public note about the next unpublished part.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    panels = [
        FieldPanel("title"),
        FieldPanel("slug"),
        FieldPanel("description"),
        FieldPanel("status"),
        FieldPanel("next_up"),
        InlinePanel("memberships", label="Parts"),
    ]

    class Meta:
        ordering = ["title", "pk"]
        verbose_name = "Blog series"
        verbose_name_plural = "Blog series"

    def __str__(self):
        return self.title


class GhostContentFields(models.Model):
    """Stable Ghost identity and timestamps used for repeatable imports."""

    ghost_id = models.CharField(max_length=64, unique=True, null=True, blank=True)
    ghost_uuid = models.UUIDField(unique=True, null=True, blank=True)
    ghost_created_at = models.DateTimeField(null=True, blank=True)
    ghost_updated_at = models.DateTimeField(null=True, blank=True)
    ghost_published_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        abstract = True


class GhostImageImport(models.Model):
    """Maps a Ghost media path to one Wagtail image for importer idempotence."""

    ghost_path = models.CharField(max_length=1024, unique=True)
    image = models.ForeignKey(
        "wagtailimages.Image",
        on_delete=models.CASCADE,
        related_name="+",
    )
    source_sha256 = models.CharField(max_length=64)

    class Meta:
        ordering = ["ghost_path"]

    def __str__(self):
        return self.ghost_path


class WagtailPageImport(models.Model):
    """Maps one namespaced Wagtail source page to its destination page."""

    source_namespace = models.CharField(max_length=128)
    source_page_id = models.PositiveBigIntegerField()
    page = models.OneToOneField(
        "blog.BlogPage",
        on_delete=models.PROTECT,
        related_name="wagtail_import",
    )
    source_live_sha256 = models.CharField(max_length=64)
    source_draft_sha256 = models.CharField(max_length=64, blank=True)
    source_first_published_at = models.DateTimeField()
    source_last_published_at = models.DateTimeField()
    target_live_sha256 = models.CharField(max_length=64)
    target_draft_sha256 = models.CharField(max_length=64, blank=True)
    imported_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["source_namespace", "source_page_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["source_namespace", "source_page_id"],
                name="blog_unique_wagtail_page_source",
            ),
        ]

    def __str__(self):
        return f"{self.source_namespace}:{self.source_page_id}"


class WagtailImageImport(models.Model):
    """Maps one namespaced Wagtail source image to a verified destination image."""

    source_namespace = models.CharField(max_length=128)
    source_image_id = models.PositiveBigIntegerField()
    image = models.ForeignKey(
        "wagtailimages.Image",
        on_delete=models.PROTECT,
        related_name="+",
    )
    source_sha256 = models.CharField(max_length=64)
    stored_sha256 = models.CharField(max_length=64)
    imported_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["source_namespace", "source_image_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["source_namespace", "source_image_id"],
                name="blog_unique_wagtail_image_source",
            ),
        ]

    def __str__(self):
        return f"{self.source_namespace}:{self.source_image_id}"


class BlogIndexPage(RoutablePageMixin, Page):
    """Signpost at ``/``, all writing at ``/writing/``, and essays at ``/essays/``.

    The page stays the Wagtail site root, so posts remain its direct children
    and keep their flat ``/<slug>/`` URLs. The default route renders the
    signpost; the ``writing/`` sub-route renders the reverse-chronological
    listing that previously lived at the root.
    """

    intro = models.TextField(blank=True)
    default_author_name = models.CharField(
        max_length=255,
        blank=True,
        help_text="Default author name for site metadata and unattributed posts.",
    )
    signpost_kicker = models.CharField(
        max_length=120,
        blank=True,
        help_text="Short mono label above the name (e.g. 'software engineer · ml systems').",
    )
    signpost_heading = models.CharField(
        max_length=160,
        blank=True,
        help_text="Landing headline. Falls back to the site name when blank.",
    )
    signpost_intro = models.TextField(
        blank=True,
        help_text="Short landing paragraph. Falls back to the site description when blank.",
    )

    content_panels = Page.content_panels + [
        FieldPanel("intro"),
        FieldPanel("default_author_name"),
        FieldPanel("signpost_kicker"),
        FieldPanel("signpost_heading"),
        FieldPanel("signpost_intro"),
        InlinePanel("signpost_links", label="Signpost links"),
    ]

    subpage_types = ["blog.BlogPage", "blog.ContentPage"]
    parent_page_types = ["home.HomePage"]

    def _published_posts(self):
        return (
            BlogPage.objects.child_of(self)
            .live()
            .public()
            .order_by("-first_published_at")
        )

    def is_root_for_site(self, site):
        """True when this index is the Wagtail Site root (flat ``/<slug>/`` posts)."""
        return bool(site and site.root_page_id == self.id)

    def listing_url(self, request=None):
        """URL of the chronological listing.

        When the index is the site root it hosts the signpost at ``/`` and the
        listing at ``/writing/``. When it is nested under a HomePage the listing
        stays at the index's own path.
        """
        site = Site.find_for_request(request) if request else None
        base = (page_path_for_site(self, site) if site else self.get_url()) or "/"
        if self.is_root_for_site(site):
            return base.rstrip("/") + "/writing/"
        return base

    def essays_url(self, request=None):
        site = Site.find_for_request(request) if request else None
        base = (page_path_for_site(self, site) if site else self.get_url()) or "/"
        return base.rstrip("/") + "/essays/"

    def _listing_context(self, request):
        posts = self._published_posts()
        paginator = Paginator(posts, 9)
        page_number = request.GET.get("page")
        page_obj = paginator.get_page(page_number)
        site = Site.find_for_request(request)

        from .series import public_series_for_index

        all_series_groups = public_series_for_index(self, site=site)
        series_post_ids = {
            part.page.pk for group in all_series_groups for part in group.parts
        }
        current_posts = list(page_obj.object_list)
        lead_post_id = current_posts[0].pk if current_posts else None
        return {
            "posts": page_obj,
            "page_obj": page_obj,
            "listing_full_url": request.build_absolute_uri(self.listing_url(request)),
            "paginator": paginator,
            "is_paginated": paginator.num_pages > 1,
            "series_groups": all_series_groups if page_obj.number == 1 else [],
            "series_count": len(all_series_groups),
            "standalone_posts": [
                post
                for post in current_posts
                if post.pk != lead_post_id and post.pk not in series_post_ids
            ],
            "applets": APPLET_CATALOG,
            "applet_count": len(APPLET_CATALOG),
            "blog_tags_enabled": getattr(settings, "BLOG_TAGS_ENABLED", False),
        }

    def _signpost_context(self, request):
        posts = self._published_posts()
        return {
            "signpost_links": list(self.signpost_links.all()),
            "featured_posts": list(posts.filter(is_featured=True)[:4]),
            "recent_posts": list(posts[:4]),
            "writing_url": self.listing_url(request),
            "applets": APPLET_CATALOG,
            "applet_count": len(APPLET_CATALOG),
        }

    @path("")
    def index_route(self, request):
        # Root index: signpost landing. Nested index: the listing at its own URL.
        site = Site.find_for_request(request)
        if self.is_root_for_site(site):
            return self.render(
                request,
                template="blog/home_signpost.html",
                context_overrides=self._signpost_context(request),
            )
        return self.render(
            request,
            context_overrides=self._listing_context(request),
        )

    @path("writing/")
    def writing_route(self, request):
        return self.render(
            request,
            context_overrides=self._listing_context(request),
        )

    @path("essays/")
    def essays_route(self, request):
        posts = self._published_posts().filter(tags__slug="essays")
        paginator = Paginator(posts, 9)
        page_obj = paginator.get_page(request.GET.get("page"))
        return self.render(
            request,
            template="blog/essays_index_page.html",
            context_overrides={
                "posts": page_obj,
                "page_obj": page_obj,
                "paginator": paginator,
                "is_paginated": paginator.num_pages > 1,
                "listing_full_url": request.build_absolute_uri(self.essays_url(request)),
                "essays_description": "Personal essays, reflections, and longer-form writing.",
            },
        )

    class Meta:
        verbose_name = "Blog Index"


class SignpostLink(Orderable):
    """One curated link shown in the signpost directory on the landing page."""

    page = ParentalKey(
        "blog.BlogIndexPage",
        on_delete=models.CASCADE,
        related_name="signpost_links",
    )
    label = models.CharField(max_length=120)
    url = models.CharField(
        max_length=500,
        help_text="Absolute URL (https://…) or a site-relative path (/about/).",
    )
    description = models.CharField(max_length=255, blank=True)

    panels = [
        FieldPanel("label"),
        FieldPanel("url"),
        FieldPanel("description"),
    ]

    def __str__(self):
        return self.label


class BlogPage(GhostContentFields, Page):
    """Individual blog post page."""

    date = models.DateField("Post date", null=True, blank=True)
    is_featured = models.BooleanField(
        default=False,
        help_text="Feature this post in editorial selections.",
    )
    force_math = models.BooleanField(
        "Math blog?",
        default=False,
        help_text=(
            "Force-load KaTeX math rendering on this post even when no math "
            "delimiters are detected in the body. Leave unchecked to rely on "
            "automatic detection."
        ),
    )
    featured_image = models.ForeignKey(
        "wagtailimages.Image",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Optional hero/share image for the post.",
    )
    social_image = models.ForeignKey(
        "wagtailimages.Image",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Optional social preview image override (OpenGraph/Twitter cards).",
    )
    abstract = models.TextField(
        blank=True,
        help_text="Optional abstract/summary used for OpenGraph and meta descriptions.",
    )
    authors = ParentalManyToManyField(
        "blog.BlogAuthor",
        blank=True,
        related_name="blog_pages",
    )
    tags = ParentalManyToManyField(
        "blog.BlogTag",
        blank=True,
        related_name="blog_pages",
    )
    body = StreamField(
        BASE_BLOCKS + [("collapsible", CollapsibleBlock())],
        blank=True,
        use_json_field=True,
    )
    body_render_cache_key = models.CharField(
        max_length=64,
        blank=True,
        default="",
        editable=False,
    )
    body_rendered_html = models.TextField(
        blank=True,
        default="",
        editable=False,
    )
    body_rendered_toc_items = models.JSONField(
        blank=True,
        default=list,
        editable=False,
    )
    body_rendered_toc_crumb = models.CharField(
        max_length=255,
        blank=True,
        default="",
        editable=False,
    )
    body_rendered_readtime_main = models.CharField(
        max_length=32,
        blank=True,
        default="",
        editable=False,
    )
    body_rendered_readtime_deep = models.CharField(
        max_length=32,
        blank=True,
        default="",
        editable=False,
    )

    content_panels = Page.content_panels + [
        FieldPanel("date"),
        FieldPanel("is_featured"),
        FieldPanel("force_math"),
        FieldPanel("featured_image"),
        FieldPanel("authors"),
        FieldPanel("tags"),
        FieldPanel("body"),
    ]

    promote_panels = Page.promote_panels + [
        FieldPanel("social_image"),
        FieldPanel("abstract"),
        HelpPanel(
            template="blog/admin/share_preview_panel.html",
            heading="Share preview",
        ),
    ]

    parent_page_types = ["blog.BlogIndexPage"]
    subpage_types = []

    def _compute_body_render_cache_key(self):
        raw_data = getattr(self.body, "raw_data", self.body)
        try:
            payload = json.dumps(
                raw_data if raw_data is not None else [],
                ensure_ascii=True,
                separators=(",", ":"),
                sort_keys=True,
            )
        except TypeError:
            payload = json.dumps(str(raw_data), ensure_ascii=True)
        versioned_payload = f"{BLOG_BODY_RENDER_VERSION}:{payload}"
        return hashlib.sha256(versioned_payload.encode("utf-8")).hexdigest()

    def _render_context_from_cache(self):
        fallback_readtime = format_minutes(0)
        # math_present is not a persisted column, so recompute it from the raw
        # body here; otherwise the flag would silently drop to False on cached
        # pages and KaTeX would not load on a math post after its first render.
        return {
            "body_html": self.body_rendered_html,
            "toc_items": self.body_rendered_toc_items or [],
            "toc_crumb": self.body_rendered_toc_crumb or "",
            "readtime_main": self.body_rendered_readtime_main or fallback_readtime,
            "readtime_deep": self.body_rendered_readtime_deep or fallback_readtime,
            "math_present": body_has_math(self.body),
        }

    def _persist_render_cache(self, body_cache_key, rendered):
        if not self.pk:
            return
        update_fields = {
            "body_render_cache_key": body_cache_key,
            "body_rendered_html": rendered.get("body_html", ""),
            "body_rendered_toc_items": rendered.get("toc_items", []) or [],
            "body_rendered_toc_crumb": rendered.get("toc_crumb", ""),
            "body_rendered_readtime_main": rendered.get("readtime_main", ""),
            "body_rendered_readtime_deep": rendered.get("readtime_deep", ""),
        }
        BlogPage.objects.filter(pk=self.pk).update(**update_fields)
        for key, value in update_fields.items():
            setattr(self, key, value)

    def get_render_context(self, request=None):
        body_cache_key = self._compute_body_render_cache_key()
        raw_data = getattr(self.body, "raw_data", self.body)
        body_has_content = bool(raw_data)
        has_usable_cache = bool(self.body_rendered_html) or not body_has_content
        if self.body_render_cache_key == body_cache_key and has_usable_cache:
            return self._render_context_from_cache()

        rendered = render_blog_body(self.body)
        is_admin_path = bool(request and (getattr(request, "path", "") or "").startswith("/admin/"))
        if self.live and self.pk and not is_admin_path:
            self._persist_render_cache(body_cache_key, rendered)
        return rendered

    def get_context(self, request):
        context = super().get_context(request)
        context.update(self.get_render_context(request=request))
        # The editor's "Math blog?" checkbox force-loads KaTeX; automatic
        # delimiter detection still applies when it is unchecked.
        context["math_present"] = context.get("math_present", False) or self.force_math
        context["blog_tags_enabled"] = getattr(settings, "BLOG_TAGS_ENABLED", False)
        site = Site.find_for_request(request)
        if site:
            index = self.get_parent().specific
            if isinstance(index, BlogIndexPage):
                context["blog_index_url"] = index.listing_url(request)
                if self.tags.filter(slug="essays").exists():
                    context["essay_archive_url"] = index.essays_url(request)
            else:
                context["blog_index_url"] = page_path_for_site(self.get_parent(), site)

        from .series import public_series_context_for_page

        series_context = public_series_context_for_page(
            self,
            self.get_parent().specific,
            site=site,
        )
        context.update(series_context)
        is_essay = "essay_archive_url" in context
        # A series part is navigated by its series. An essay is the exception: its
        # previous and next links stay within the essays, in a series or not.
        if is_essay or not series_context["post_series"]:
            neighbours = BlogPage.objects.child_of(self.get_parent()).live().public()
            if is_essay:
                neighbours = neighbours.filter(tags__slug="essays")
            siblings = list(neighbours.order_by("first_published_at", "pk"))
            current_index = next(
                (index for index, post in enumerate(siblings) if post.pk == self.pk),
                None,
            )
            if current_index is not None:
                if current_index > 0:
                    context["previous_post"] = siblings[current_index - 1]
                if current_index + 1 < len(siblings):
                    context["next_post"] = siblings[current_index + 1]
        return context

    @property
    def primary_author(self):
        return self.authors.first()

    class Meta:
        verbose_name = "Blog Post"


class BlogSeriesMembership(Orderable):
    """One ordered post placement inside a blog series."""

    series = ParentalKey(
        "blog.BlogSeries",
        on_delete=models.CASCADE,
        related_name="memberships",
    )
    page = models.ForeignKey(
        "blog.BlogPage",
        on_delete=models.CASCADE,
        related_name="series_memberships",
    )
    is_primary = models.BooleanField(
        default=False,
        help_text="Use this series for the post band and in-series navigation.",
    )

    panels = [
        FieldPanel("page"),
        FieldPanel("is_primary"),
    ]

    def clean(self):
        super().clean()
        if not self.is_primary or not self.page_id:
            return
        if (
            BlogSeriesMembership.objects.filter(
                page_id=self.page_id,
                is_primary=True,
            )
            .exclude(pk=self.pk)
            .exists()
        ):
            raise ValidationError(
                {"is_primary": "This post already has a primary series."}
            )

    class Meta:
        ordering = ["sort_order", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["series", "page"],
                name="blog_unique_series_page",
            ),
            models.UniqueConstraint(
                fields=["page"],
                condition=models.Q(is_primary=True),
                name="blog_one_primary_series_per_page",
            ),
        ]

    def __str__(self):
        return f"{self.series}: {self.page}"


class ContentPage(GhostContentFields, Page):
    """Generic, safely rendered content such as the imported About page."""

    body = StreamField(
        BASE_BLOCKS,
        blank=True,
        use_json_field=True,
    )

    content_panels = Page.content_panels + [
        FieldPanel("body"),
    ]

    parent_page_types = ["blog.BlogIndexPage"]
    subpage_types = []

    class Meta:
        verbose_name = "Content Page"


@receiver(page_published)
def precompute_blog_body_render_cache(sender, **kwargs):
    instance = kwargs.get("instance")
    if instance is None:
        return
    specific = getattr(instance, "specific", instance)
    if not isinstance(specific, BlogPage):
        return
    rendered = render_blog_body(specific.body)
    body_cache_key = specific._compute_body_render_cache_key()
    specific._persist_render_cache(body_cache_key, rendered)
