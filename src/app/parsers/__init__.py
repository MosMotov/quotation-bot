def __getattr__(name):
    if name == 'FixtureEnquiryParser':
        from app.parsers.fixture_enquiries import FixtureEnquiryParser
        return FixtureEnquiryParser
    raise AttributeError(name)

__all__ = ["FixtureEnquiryParser"]
