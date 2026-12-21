from django.urls import path

from . import channels_views, config_views, restream_views, views

urlpatterns = [
    path("", config_views.config_page, name="home"),
    path("config/", config_views.config_page, name="config_page"),
    path("api/config/schema/", config_views.config_schema, name="config_schema"),
    path("api/config/", config_views.config_api, name="config_api"),
    path("show/", config_views.show_page, name="show_page"),
    path("api/show/", config_views.show_api, name="show_api"),
    path("api/restream/", restream_views.restream_api, name="restream_api"),
    path("api/restream/connect/", restream_views.restream_connect, name="restream_connect"),
    path("restream/callback/", restream_views.restream_callback, name="restream_callback"),
    path("api/channels/", channels_views.channels_api, name="channels_api"),
    path("api/channels/thumbnail/", channels_views.channels_thumbnail, name="channels_thumbnail"),
    path("api/channels/<str:name>/connect/", channels_views.channels_connect, name="channels_connect"),
    path("api/channels/<str:name>/", channels_views.channels_disconnect, name="channels_disconnect"),
    path("channels/<str:name>/callback/", channels_views.channels_callback, name="channels_callback"),
    path("api/destinations/", channels_views.destinations_api, name="destinations_api"),
    path("api/target-time/", views.target_time, name="target_time"),
    path("api/push-json/", views.push_json, name="push_json"),
]
