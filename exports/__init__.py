from redbot.core.utils import get_end_user_data_statement

from .cog import Exports

__red_end_user_data_statement__ = get_end_user_data_statement(file=__file__)


async def setup(bot):
    await bot.add_cog(Exports(bot))
