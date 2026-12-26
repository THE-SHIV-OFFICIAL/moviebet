import unittest
from util.api_utils import parse_episode, movie_doc, episode_tag


class EpisodeTests(unittest.TestCase):
    def ep(self, name, caption=None):
        e = parse_episode(name, caption)
        return e['season'], e['episode'], e['episode_end']

    def test_formats(self):
        self.assertEqual(self.ep('Mirzapur S01E01 720p.mkv'), (1, 1, None))
        self.assertEqual(self.ep('Mirzapur.S1.E1.mkv'), (1, 1, None))
        self.assertEqual(self.ep('Loki S02 EP03'), (2, 3, None))
        self.assertEqual(self.ep('Panchayat Season 2 Episode 5'), (2, 5, None))
        self.assertEqual(self.ep('Show 1x05'), (1, 5, None))
        self.assertEqual(self.ep('The Boys S04E01-E03'), (4, 1, 3))
        self.assertEqual(self.ep('Farzi EP07'), (1, 7, None))
        self.assertEqual(self.ep('Pushpa 2 The Rule 2024 1080p'), (None, None, None))
        self.assertEqual(self.ep('Hera Pheri Part 2 2006'), (None, None, None))

    def test_cross_verify_file_name_wins(self):
        e = parse_episode('Mirzapur S01E02 720p', 'Mirzapur S01E03')
        self.assertEqual((e['season'], e['episode'], e['ep_verified']), (1, 2, False))
        e = parse_episode('Mirzapur 720p', 'Mirzapur S02E04')
        self.assertEqual((e['season'], e['episode'], e['ep_verified']), (2, 4, True))

    def test_name_saved_with_tag(self):
        d = movie_doc('F', 'Mirzapur.2018.S01E01.720p.Hindi.mkv', '', 1, 'video', 'video/mp4')
        self.assertEqual((d['name'], d['title'], d['season'], d['episode']), ('Mirzapur S01E01', 'Mirzapur', 1, 1))
        self.assertEqual(d['episode_label'], 'Season 1 Episode 1')
        self.assertEqual(movie_doc('F', 'Pushpa 2 The Rule 2024 1080p', '', 1, 'v', 'm')['name'], 'Pushpa 2 The Rule')

    def test_episodes_not_deduped_together(self):
        a = movie_doc('A', 'Mirzapur S01E01 720p', '', 5, 'v', 'm')
        b = movie_doc('B', 'Mirzapur S01E02 720p', '', 5, 'v', 'm')
        self.assertNotEqual(a['dkey'], b['dkey'])

    def test_combined_range(self):
        d = movie_doc('F', 'The Boys S04E01-E03 720p', '', 1, 'v', 'm')
        self.assertEqual((d['name'], d['episodes'], d['combined']), ('The Boys S04E01-E03', [1, 2, 3], True))
        self.assertEqual(movie_doc('F', 'Loki S02E01E02E03', '', 1, 'v', 'm')['episodes'], [1, 2, 3])
        self.assertEqual(movie_doc('F', 'Farzi EP01-03', '', 1, 'v', 'm')['episodes'], [1, 2, 3])
        self.assertFalse(movie_doc('F', 'Mirzapur S01E05', '', 1, 'v', 'm')['combined'])

    def test_combined_whole_season(self):
        d = movie_doc('F', 'Panchayat Season 2 Combined 720p', '', 1, 'v', 'm')
        self.assertEqual((d['name'], d['all_episodes'], d['combined']), ('Panchayat S02 Combined', True, True))
        self.assertTrue(movie_doc('F', 'Mirzapur S03 Complete', '', 1, 'v', 'm')['all_episodes'])

    def test_tag(self):
        self.assertEqual(episode_tag(3, None), 'S03')
        self.assertEqual(episode_tag(1, 1, 3), 'S01E01-E03')


class AnimeCartoonKdramaTests(unittest.TestCase):
    """Anime, cartoons and K-dramas must be saved with the right title, season/episode and category."""
    def doc(self, name, caption=''):
        return movie_doc('F' + name, name, caption, 1, 'video', 'video/x-matroska')

    def test_anime_release_names(self):
        cases = {
            '[SubsPlease] One Piece - 1071 (1080p) [ABCD1234].mkv': ('One Piece S01E1071', 'anime'),
            '[Erai-raws] Jujutsu Kaisen 2nd Season - 05 [1080p][Multiple Subtitle].mkv': ('Jujutsu Kaisen S02E05', 'anime'),
            'Demon.Slayer.S03E07.1080p.Dual.Audio.Hindi.Japanese.x265.mkv': ('Demon Slayer S03E07', 'anime'),
            '[Judas] Kimetsu no Yaiba - S04E08.mkv': ('Kimetsu no Yaiba S04E08', 'anime'),
            'Naruto Shippuden - 045 [720p] Hindi Dubbed.mkv': ('Naruto Shippuden S01E45', 'series'),
            'One Punch Man 2nd Season 03 720p.mkv': ('One Punch Man S02E03', 'series'),
            'One Piece EP1071 Hindi 720p.mkv': ('One Piece S01E1071', 'series'),
        }
        for name, (want, category) in cases.items():
            d = self.doc(name)
            self.assertEqual((d['name'], d['category']), (want, category), name)

    def test_cartoon_names(self):
        d = self.doc('Motu Patlu Cartoon Episode 12 Hindi.mp4')
        self.assertEqual((d['season'], d['episode'], d['category']), (1, 12, 'cartoon'))
        d = self.doc('Doraemon Hindi Episode 245.mp4')
        self.assertEqual((d['name'], d['episode']), ('Doraemon S01E245', 245))
        self.assertEqual(self.doc('Ben 10 Classic Season 2 Episode 3 Hindi.mp4')['name'], 'Ben 10 Classic S02E03')

    def test_kdrama_names(self):
        d = self.doc('Squid.Game.S01E01.KOREAN.1080p.NF.WEB-DL.DDP5.1.x264.mkv')
        self.assertEqual((d['name'], d['category'], d['languages']), ('Squid Game S01E01', 'kdrama', ['Korean']))
        d = self.doc('Vincenzo.E05.2021.720p.Hindi.Korean.mkv')
        self.assertEqual((d['name'], d['year'], d['category']), ('Vincenzo S01E05', 2021, 'kdrama'))
        self.assertEqual(self.doc('Crash Landing on You (2019) S01 EP16 Hindi Dubbed 720p.mkv')['name'],
                         'Crash Landing on You S01E16')

    def test_movies_with_a_dash_or_number_stay_movies(self):
        for name, want in {'John Wick - 4 (2023) 1080p.mkv': 'John Wick 4',
                           'Spider-Man - No Way Home 2021 1080p.mkv': 'Spider Man No Way Home',
                           'Mission Impossible - 7 Hindi.mkv': 'Mission Impossible 7',
                           'Kung Fu Panda 4 2024 1080p.mkv': 'Kung Fu Panda 4'}.items():
            d = self.doc(name)
            self.assertEqual((d['name'], d['episode'], d['category']), (want, None, 'movie'), name)

    def test_tmdb_facts_decide_the_category(self):
        from util.api_utils import guess_category, normalize_category
        self.assertEqual(guess_category('Naruto - 045.mkv', is_series=True, genre_ids=[16, 10759], original_language='ja'), 'anime')
        self.assertEqual(guess_category('Your Name 2016.mkv', genre_ids=[16, 18], original_language='ja'), 'anime')
        self.assertEqual(guess_category('Doraemon E01.mkv', is_series=True, genre_ids=[16], origin_country=['JP']), 'anime')
        self.assertEqual(guess_category('Ben 10 S01E01.mkv', is_series=True, genre_ids=[16], original_language='en'), 'cartoon')
        self.assertEqual(guess_category('Kung Fu Panda 4.mkv', genre_ids=[16, 35], original_language='en'), 'cartoon')
        self.assertEqual(guess_category('Squid Game S01E01.mkv', is_series=True, genre_ids=[18], original_language='ko'), 'kdrama')
        self.assertEqual(guess_category('Parasite 2019.mkv', genre_ids=[18], original_language='ko'), 'movie')
        self.assertEqual(guess_category('Mirzapur S01E01.mkv', is_series=True, genre_ids=[80], original_language='hi'), 'series')
        self.assertEqual([normalize_category(x) for x in ('Anime', 'k-drama', 'cartoons', 'movies', 'xyz', '')],
                         ['anime', 'kdrama', 'cartoon', 'movie', None, None])


if __name__ == '__main__':
    unittest.main()
