from django.db import models
class PluginConfig(models.Model):
    key = models.CharField(max_length=128); enabled = models.BooleanField(default=True); settings = models.JSONField(default=dict)
    slug = models.CharField(max_length=128, blank=True, default="")
