from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from meshapi.models import Building, Install, Link, Member, Node, Sector
from meshapi.tests.sample_data import sample_building, sample_device, sample_install, sample_member, sample_node
from meshapi.views.model_api import BuildingList, DeviceList, LinkList, NodeList, SectorList


class TestListQueries(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = User.objects.create_superuser(username="admin")
        member = Member.objects.create(**sample_member)
        sectors = []
        for number in range(101, 104):
            node = Node.objects.create(network_number=number, **sample_node)
            building = Building.objects.create(primary_node=node, **sample_building)
            Install.objects.create(building=building, node=node, member=member, **sample_install)
            sectors.append(Sector.objects.create(node=node, azimuth=90, width=120, radius=0.3, **sample_device))

        for index, sector in enumerate(sectors):
            Link.objects.create(from_device=sector, to_device=sectors[index - 1], status=Link.LinkStatus.ACTIVE)

    def test_list_query_counts(self) -> None:
        # One count, one page, and one query per prefetched collection.
        for view, queries in [(NodeList, 5), (DeviceList, 4), (LinkList, 2), (SectorList, 4), (BuildingList, 4)]:
            for size in (1, 3):
                with self.subTest(view=view.__name__, page_size=size):
                    request = APIRequestFactory().get("/", {"page_size": size})
                    force_authenticate(request, user=self.user)
                    with self.assertNumQueries(queries):
                        response = view.as_view()(request)
                        response.render()
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(len(response.data["results"]), size)
