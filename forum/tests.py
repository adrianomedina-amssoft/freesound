#
# Freesound is (c) MUSIC TECHNOLOGY GROUP, UNIVERSITAT POMPEU FABRA
#
# Freesound is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# Freesound is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
#
# Authors:
#     See AUTHORS file.
#
from django.contrib.auth.models import User
from django.test import TestCase

from accounts.models import DeletedUser
from forum.models import Forum, Post, Thread


class ForumPostSignalTestCase(TestCase):
    """Tests for the pre/post save signals on Forum, Thread, and Post objects"""

    def setUp(self):
        self.user = User.objects.create_user("testuser", password="testpass", email="email@freesound.org")
        self.forum = Forum.objects.create(name="testForum", name_slug="test_forum", description="test")
        self.thread = Thread.objects.create(forum=self.forum, title="testThread", author=self.user)

    def test_add_unmoderated_post(self):
        """Some users' posts are created unmoderated, this should not update summary values"""

        self.assertEqual(self.thread.num_posts, 0)
        self.assertEqual(self.forum.num_posts, 0)
        post = Post.objects.create(thread=self.thread, author=self.user, body="", moderation_state="NM")

        self.thread.refresh_from_db()
        self.assertEqual(self.thread.num_posts, 0)
        self.forum.refresh_from_db()
        self.assertEqual(self.forum.num_posts, 0)

    def test_add_moderated_post(self):
        """Whitelisted users' posts are automatically moderated OK and immediately available.
        The default moderation state is OK
        """

        self.assertEqual(self.thread.num_posts, 0)
        self.assertEqual(self.forum.num_posts, 0)
        post = Post.objects.create(thread=self.thread, author=self.user, body="")

        self.thread.refresh_from_db()
        self.assertEqual(self.thread.num_posts, 1)
        self.assertEqual(self.thread.last_post, post)
        self.forum.refresh_from_db()
        self.assertEqual(self.forum.num_posts, 1)
        self.assertEqual(self.forum.last_post, post)

    def test_moderate_post(self):
        """A post whose moderation status is changed to OK causes counts to increase"""

        post = Post.objects.create(thread=self.thread, author=self.user, body="", moderation_state="NM")

        self.thread.refresh_from_db()
        # Thread initially has no posts...
        self.assertEqual(self.thread.num_posts, 0)

        post.moderation_state = "OK"
        post.save()

        # But after post moderation it has one
        self.thread.refresh_from_db()
        self.assertEqual(self.thread.num_posts, 1)
        self.assertEqual(self.thread.last_post, post)

    def test_moderate_post_not_latest(self):
        """When a post is moderated, it might not be the most recent post of a thread or forum"""

        firstpost = Post.objects.create(thread=self.thread, author=self.user, body="", moderation_state="NM")
        secondpost = Post.objects.create(thread=self.thread, author=self.user, body="", moderation_state="OK")

        self.thread.refresh_from_db()
        # Last post of the thread is the most recently created one
        self.assertEqual(self.thread.last_post, secondpost)

        firstpost.moderation_state = "OK"
        firstpost.save()

        # After the first post is moderated, last post of the thread is still the most recent one
        self.thread.refresh_from_db()
        self.assertEqual(self.thread.num_posts, 2)
        self.assertEqual(self.thread.last_post, secondpost)

    def test_remove_moderated_post(self):
        """Removing a moderated post decreases count and might change last_post"""

        firstpost = Post.objects.create(thread=self.thread, author=self.user, body="first", moderation_state="OK")
        secondpost = Post.objects.create(thread=self.thread, author=self.user, body="second", moderation_state="OK")
        thirdpost = Post.objects.create(thread=self.thread, author=self.user, body="third", moderation_state="OK")
        self.thread.first_post = firstpost
        self.thread.save(update_fields=["first_post"])

        self.thread.refresh_from_db()
        self.assertEqual(self.thread.num_posts, 3)
        self.assertEqual(self.thread.first_post, firstpost)
        self.assertEqual(self.thread.last_post, thirdpost)

        thirdpost.delete()

        self.thread.refresh_from_db()
        self.assertEqual(self.thread.num_posts, 2)
        self.assertEqual(self.thread.first_post, firstpost)
        self.assertEqual(self.thread.last_post, secondpost)

        firstpost.delete()

        self.thread.refresh_from_db()
        self.assertEqual(self.thread.num_posts, 1)
        self.assertEqual(self.thread.first_post, secondpost)
        self.assertEqual(self.thread.last_post, secondpost)

    def test_remove_unmoderated_post(self):
        """Removing an unmoderated post does not decrease count or change last_post"""

        firstpost = Post.objects.create(thread=self.thread, author=self.user, body="", moderation_state="OK")
        secondpost = Post.objects.create(thread=self.thread, author=self.user, body="", moderation_state="NM")

        self.thread.refresh_from_db()
        # Last post of the thread is the moderated one
        self.assertEqual(self.thread.num_posts, 1)
        self.assertEqual(self.thread.last_post, firstpost)

        secondpost.delete()

        # After the unmoderated post is deleted, no values on the thread have changed
        self.thread.refresh_from_db()
        self.assertEqual(self.thread.num_posts, 1)
        self.assertEqual(self.thread.last_post, firstpost)

    def test_remove_only_post_moderated(self):
        """If the only moderated post of a thread is deleted, the thread is removed"""

        post = Post.objects.create(thread=self.thread, author=self.user, body="", moderation_state="OK")

        self.thread.refresh_from_db()
        self.assertEqual(self.thread.num_posts, 1)

        post.delete()

        with self.assertRaises(Thread.DoesNotExist):
            self.thread.refresh_from_db()

    def test_remove_only_post_unmoderated(self):
        """If the only unmoderated post of a thread is deleted, the thread is removed"""

        post = Post.objects.create(thread=self.thread, author=self.user, body="", moderation_state="NM")
        self.thread.first_post = post
        self.thread.save()
        post.delete()

        with self.assertRaises(Thread.DoesNotExist):
            self.thread.refresh_from_db()

    def test_remove_last_post_unmoderated(self):
        """If there is still an unmoderated post on a thread, the thread is not removed"""

        modpost = Post.objects.create(thread=self.thread, author=self.user, body="", moderation_state="OK")
        unmodpost = Post.objects.create(thread=self.thread, author=self.user, body="", moderation_state="NM")

        self.thread.refresh_from_db()
        self.thread.first_post = modpost
        self.thread.save()

        self.assertEqual(self.thread.num_posts, 1)

        modpost.delete()

        # The thread still exists, but it has no post data
        self.thread.refresh_from_db()
        self.assertEqual(self.thread.num_posts, 0)
        self.assertEqual(self.thread.last_post, None)

    def test_remove_first_post_set_to_moderated(self):
        """If the first post of a thread is removed, update it to the next earliest post"""
        firstpost = Post.objects.create(thread=self.thread, author=self.user, body="", moderation_state="OK")
        secondpost = Post.objects.create(thread=self.thread, author=self.user, body="", moderation_state="OK")
        self.thread.first_post = firstpost
        self.thread.save()

        firstpost.delete()
        self.thread.refresh_from_db()
        self.assertEqual(self.thread.first_post, secondpost)

    def test_remove_first_post_set_to_unmoderated(self):
        """If the first post of a thread is removed, update it to the next post even if it's unmoderated"""
        firstpost = Post.objects.create(thread=self.thread, author=self.user, body="", moderation_state="OK")
        secondpost = Post.objects.create(thread=self.thread, author=self.user, body="", moderation_state="NM")
        self.thread.refresh_from_db()
        self.thread.first_post = firstpost
        self.thread.save()

        self.assertEqual(self.thread.first_post, firstpost)
        firstpost.delete()
        self.thread.refresh_from_db()

        self.assertEqual(self.thread.first_post, secondpost)

    def test_remove_post_last_in_thread_not_in_forum(self):
        """If the last post of a thread is removed, the last post of the forum may be
        from a different thread"""

        otherthread = Thread.objects.create(forum=self.forum, title="Another thread", author=self.user)

        t1post1 = Post.objects.create(thread=self.thread, author=self.user, body="", moderation_state="OK")
        t1post2 = Post.objects.create(thread=self.thread, author=self.user, body="", moderation_state="OK")
        t2post = Post.objects.create(thread=otherthread, author=self.user, body="", moderation_state="OK")

        self.thread.refresh_from_db()
        otherthread.refresh_from_db()
        self.forum.refresh_from_db()

        self.assertEqual(self.thread.last_post, t1post2)
        self.assertEqual(otherthread.last_post, t2post)
        self.assertEqual(self.forum.last_post, t2post)

        t1post2.delete()

        self.thread.refresh_from_db()
        otherthread.refresh_from_db()
        self.forum.refresh_from_db()

        # After deleting t1post2, the last post of thread1 has changed, but not the last post of the forum
        self.assertEqual(self.thread.last_post, t1post1)
        self.assertEqual(self.forum.last_post, t2post)


class ForumPostCascadeDeleteTestCase(TestCase):
    """Tests that thread and forum last_post/num_posts are correctly updated when posts are
    deleted in cascade together with their author, e.g. when a spammer user is deleted (#1575)"""

    def setUp(self):
        self.user = User.objects.create_user("testuser", password="testpass", email="email@freesound.org")
        self.spammer = User.objects.create_user("spammer", password="testpass", email="spammer@freesound.org")
        self.forum = Forum.objects.create(name="testForum", name_slug="test_forum", description="test")
        self.thread = Thread.objects.create(forum=self.forum, title="testThread", author=self.user)
        self.first_post = Post.objects.create(thread=self.thread, author=self.user, body="", moderation_state="OK")
        self.spam_post = Post.objects.create(thread=self.thread, author=self.spammer, body="", moderation_state="OK")

    def assert_counts_updated_after_spammer_deletion(self):
        self.thread.refresh_from_db()
        self.forum.refresh_from_db()
        self.assertEqual(self.thread.num_posts, 1)
        self.assertEqual(self.thread.last_post, self.first_post)
        self.assertEqual(self.forum.num_posts, 1)
        self.assertEqual(self.forum.last_post, self.first_post)

    def test_delete_user_object_cascade(self):

        self.spammer.delete()
        self.assert_counts_updated_after_spammer_deletion()

    def test_delete_spammer_user_from_db(self):

        self.spammer.profile.delete_user(
            delete_user_object_from_db=True, deletion_reason=DeletedUser.DELETION_REASON_SPAMMER
        )
        self.assert_counts_updated_after_spammer_deletion()


class ForumThreadSignalTestCase(TestCase):
    """Test signals of the Thread object"""

    def test_add_and_remove_thread(self):
        # Add new Thread and check if signal updates num_threads value

        user = User.objects.create_user("testuser", password="testpass", email="email@freesound.org")
        forum = Forum.objects.create(name="Second Forum", name_slug="second_forum", description="another forum")

        forum.refresh_from_db()
        self.assertEqual(forum.num_threads, 0)
        thread = Thread.objects.create(forum=forum, title="testThread", author=user)
        forum.refresh_from_db()
        self.assertEqual(forum.num_threads, 1)

        thread2 = Thread.objects.create(forum=forum, title="testThread", author=user)
        forum.refresh_from_db()
        self.assertEqual(forum.num_threads, 2)

        # Now remove one thread and check if the values are updated correctly
        thread2.delete()
        forum.refresh_from_db()
        self.assertEqual(forum.num_threads, 1)

        # Now remove the last threads and check if the values are updated correctly
        thread.delete()
        forum.refresh_from_db()
        self.assertEqual(forum.num_threads, 0)
